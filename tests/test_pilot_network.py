from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import unittest


_TEMPLATE = Path(__file__).resolve().parents[1] / "deploy/aws/pilot-network.json"


def ref(name):
    return {"Ref": name}


def references(value):
    if isinstance(value, dict):
        if "Ref" in value:
            yield value["Ref"]
        if "Fn::Sub" in value:
            yield from re.findall(r"\$\{([^}]+)\}", value["Fn::Sub"])
        for nested in value.values():
            yield from references(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from references(nested)


class PilotNetworkTests(unittest.TestCase):
    def setUp(self):
        self.template = json.loads(_TEMPLATE.read_text())
        self.resources = self.template["Resources"]

    def properties(self, name):
        return self.resources[name]["Properties"]

    def test_only_private_ipv4_network_resources(self):
        self.assertCountEqual([resource["Type"] for resource in self.resources.values()], [
            "AWS::EC2::VPC", "AWS::EC2::Subnet", "AWS::EC2::RouteTable",
            "AWS::EC2::SubnetRouteTableAssociation", "AWS::EC2::SecurityGroup",
            "AWS::EC2::SecurityGroup", "AWS::EC2::SecurityGroupIngress",
            "AWS::EC2::VPCEndpoint", "AWS::EC2::VPCEndpoint", "AWS::EC2::VPCEndpoint",
        ])
        self.assertEqual(self.properties("Vpc"), {
            "CidrBlock": ref("VpcCidr"), "EnableDnsSupport": True, "EnableDnsHostnames": True,
        })
        self.assertEqual(self.properties("PrivateSubnet"), {
            "VpcId": ref("Vpc"), "CidrBlock": ref("SubnetCidr"),
            "AvailabilityZone": ref("AvailabilityZone"), "MapPublicIpOnLaunch": False,
            "AssignIpv6AddressOnCreation": False,
        })
        self.assertEqual(self.properties("PrivateRouteTable"), {"VpcId": ref("Vpc")})
        self.assertEqual(self.properties("PrivateSubnetRoutes"), {
            "RouteTableId": ref("PrivateRouteTable"), "SubnetId": ref("PrivateSubnet"),
        })

    def test_only_required_private_dns_interface_endpoints(self):
        for resource, service in (("SsmEndpoint", "ssm"), ("SsmMessagesEndpoint", "ssmmessages")):
            with self.subTest(service=service):
                self.assertEqual(self.properties(resource), {
                    "VpcEndpointType": "Interface", "VpcId": ref("Vpc"), "IpAddressType": "ipv4",
                    "ServiceName": {"Fn::Sub": f"com.amazonaws.${{AWS::Region}}.{service}"},
                    "PrivateDnsEnabled": True, "SubnetIds": [ref("PrivateSubnet")],
                    "SecurityGroupIds": [ref("InterfaceEndpointSecurityGroup")],
                })

    def test_s3_gateway_only_allows_tls_put_to_configured_prefix(self):
        self.assertEqual(self.properties("S3Endpoint"), {
            "VpcEndpointType": "Gateway", "VpcId": ref("Vpc"), "IpAddressType": "ipv4",
            "ServiceName": {"Fn::Sub": "com.amazonaws.${AWS::Region}.s3"},
            "RouteTableIds": [ref("PrivateRouteTable")],
            "PolicyDocument": {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": "*", "Action": "s3:PutObject",
                "Resource": {"Fn::Sub": "arn:${AWS::Partition}:s3:::${BackupBucketName}/${BackupPrefix}/*"},
                "Condition": {"Bool": {"aws:SecureTransport": "true"}},
            }]},
        })
        parameters = self.template["Parameters"]
        self.assertEqual(set(parameters), {
            "VpcCidr", "SubnetCidr", "AvailabilityZone", "S3PrefixListId", "BackupBucketName", "BackupPrefix",
        })
        for parameter in parameters.values():
            self.assertNotIn("Default", parameter)
        for key in ("BackupPrefix", "BackupBucketName"):
            pattern = parameters[key]["AllowedPattern"]
            for value in ("", "*", "pilot/*", "pilot?copy", "${aws:username}"):
                with self.subTest(key=key, value=value):
                    self.assertIsNone(re.fullmatch(pattern, value))
        self.assertRegex("pilot/daily", parameters["BackupPrefix"]["AllowedPattern"])
        self.assertRegex("eu-west-1a", parameters["AvailabilityZone"]["AllowedPattern"])
        self.assertNotRegex("eu-west-2a", parameters["AvailabilityZone"]["AllowedPattern"])

    def test_backup_policy_rejects_sibling_prefix_and_non_write_requests(self):
        (rule,) = self.properties("S3Endpoint")["PolicyDocument"]["Statement"]
        pattern = (
            rule["Resource"]["Fn::Sub"]
            .replace("${AWS::Partition}", "aws")
            .replace("${BackupBucketName}", "approved-backups")
            .replace("${BackupPrefix}", "pilot/daily")
        )
        for action, target, tls, expected in (
            ("PutObject", "approved-backups/pilot/daily/obj", True, True),
            ("PutObject", "approved-backups/pilot/daily2/obj", True, False),
            ("PutObject", "approved-backups/pilot/daily", True, False),
            ("PutObject", "other-backups/pilot/daily/obj", True, False),
            ("PutObject", "approved-backups/pilot/daily/obj", False, False),
            ("GetObject", "approved-backups/pilot/daily/obj", True, False),
            ("ListBucket", "approved-backups", True, False),
            ("DeleteObject", "approved-backups/pilot/daily/obj", True, False),
        ):
            with self.subTest(action=action, target=target, tls=tls):
                allowed = (
                    rule["Condition"]["Bool"]["aws:SecureTransport"] == str(tls).lower()
                    and rule["Action"] == f"s3:{action}"
                    and fnmatchcase(f"arn:aws:s3:::{target}", pattern)
                )
                self.assertEqual(allowed, expected)

    def test_groups_have_only_narrow_rules_and_no_cycles(self):
        ec2 = self.properties("PilotInstanceSecurityGroup")
        endpoint = self.properties("InterfaceEndpointSecurityGroup")
        tls = {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443}
        self.assertEqual(ec2.get("SecurityGroupIngress", []), [])
        self.assertEqual(ec2["SecurityGroupEgress"], [
            {**tls, "DestinationSecurityGroupId": ref("InterfaceEndpointSecurityGroup")},
            {**tls, "DestinationPrefixListId": ref("S3PrefixListId")},
        ])
        self.assertEqual(endpoint.get("SecurityGroupIngress", []), [])
        self.assertEqual(endpoint["SecurityGroupEgress"], [{"IpProtocol": "-1", "CidrIp": "127.0.0.1/32"}])
        self.assertEqual(self.properties("InterfaceEndpointIngress"), {
            **tls, "GroupId": ref("InterfaceEndpointSecurityGroup"),
            "SourceSecurityGroupId": ref("PilotInstanceSecurityGroup"),
        })
        pending = {key: set(references(value)) & self.resources.keys()
                   for key, value in self.resources.items()}
        while pending:
            ready = {key for key, dependencies in pending.items() if not dependencies}
            self.assertTrue(ready, f"Circular dependencies: {pending}")
            pending = {key: dependencies - ready for key, dependencies in pending.items() if key not in ready}

    def test_future_ec2_outputs(self):
        expected = {
            "VpcId": "Vpc", "PrivateSubnetId": "PrivateSubnet",
            "PilotInstanceSecurityGroupId": "PilotInstanceSecurityGroup",
            "AvailabilityZone": "AvailabilityZone",
        }
        self.assertEqual({name: output["Value"] for name, output in self.template["Outputs"].items()},
                         {name: ref(target) for name, target in expected.items()})
