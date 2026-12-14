import json
from pathlib import Path
import unittest


_DEPLOY = Path(__file__).resolve().parents[1] / "deploy/aws"


def load(name):
    return json.loads((_DEPLOY / f"pilot-{name}.json").read_text())


def ref(name):
    return {"Ref": name}


class PilotInstanceRoleTests(unittest.TestCase):
    def setUp(self):
        self.template = load("instance-role")
        self.resources = self.template["Resources"]
        self.role = self.resources["PilotInstanceRole"]["Properties"]
        (self.policy,) = self.role["Policies"]
        self.rules = {rule["Sid"]: rule for rule in self.policy["PolicyDocument"]["Statement"]}

    def test_only_ec2_trust_and_exactly_one_role_in_profile(self):
        self.assertCountEqual([resource["Type"] for resource in self.resources.values()],
                              ["AWS::IAM::Role", "AWS::IAM::InstanceProfile"])
        self.assertEqual(set(self.role), {"AssumeRolePolicyDocument", "Policies"})
        self.assertEqual(self.role["AssumeRolePolicyDocument"], {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"},
                           "Action": "sts:AssumeRole"}],
        })
        self.assertEqual(self.resources["PilotInstanceProfile"]["Properties"], {"Roles": [ref("PilotInstanceRole")]})

    def test_only_agent_heartbeat_and_channel_actions(self):
        expected = {
            "ReportInstanceHeartbeat": (
                "ssm:UpdateInstanceInformation",
                {"Fn::Sub": "arn:${AWS::Partition}:ec2:${AWS::Region}:${AWS::AccountId}:instance/*"},
                "SsmEndpointId",
            ),
            "ManageAgentChannels": ([
                "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel",
                "ssmmessages:OpenControlChannel",
            ], "*", "SsmMessagesEndpointId"),
            "OpenAgentDataChannel": (
                "ssmmessages:OpenDataChannel",
                {"Fn::Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:session/*"},
                "SsmMessagesEndpointId",
            ),
        }
        statements = self.policy["PolicyDocument"]["Statement"]
        self.assertEqual(self.policy["PolicyDocument"]["Version"], "2012-10-17")
        self.assertCountEqual([r["Sid"] for r in statements], [*expected, "WritePilotBackups"])
        for sid, (action, resource, endpoint) in expected.items():
            with self.subTest(sid=sid):
                self.assertEqual(self.rules[sid], {
                    "Sid": sid, "Effect": "Allow", "Action": action, "Resource": resource,
                    "Condition": {"StringEquals": {
                        "aws:RequestedRegion": ref("AWS::Region"), "aws:SourceVpce": ref(endpoint),
                    }},
                })

    def test_backup_writes_are_conditional_and_restricted_to_endpoint_and_prefix(self):
        self.assertEqual(self.rules["WritePilotBackups"], {
            "Sid": "WritePilotBackups", "Effect": "Allow", "Action": "s3:PutObject",
            "Resource": {"Fn::Sub": "arn:${AWS::Partition}:s3:::${BackupBucketName}/${BackupPrefix}/*"},
            "Condition": {
                "StringEquals": {"aws:SourceVpce": ref("S3EndpointId"), "s3:if-none-match": "*"},
                "Bool": {"aws:SecureTransport": "true"},
            },
        })
        network = load("network")["Resources"]["S3Endpoint"]["Properties"]["PolicyDocument"]["Statement"][0]
        self.assertEqual(self.rules["WritePilotBackups"]["Resource"], network["Resource"])

    def test_explicit_inputs_and_handoff_to_compute_and_bucket(self):
        params = self.template["Parameters"]
        backups = load("backups")["Parameters"]
        endpoint_inputs = {"SsmEndpointId", "SsmMessagesEndpointId"}
        self.assertEqual(set(params), {"BackupBucketName", "BackupPrefix", "S3EndpointId"} | endpoint_inputs)
        for name, parameter in params.items():
            self.assertEqual(parameter["Type"], "String")
            self.assertNotIn("Default", parameter)
            contract_name = "S3EndpointId" if name in endpoint_inputs else name
            self.assertEqual(parameter["AllowedPattern"], backups[contract_name]["AllowedPattern"])
        self.assertEqual({name: output["Value"] for name, output in self.template["Outputs"].items()}, {
            "InstanceProfileName": ref("PilotInstanceProfile"),
            "BackupWriterRoleArn": {"Fn::GetAtt": ["PilotInstanceRole", "Arn"]},
        })
        self.assertEqual(load("compute")["Resources"]["PilotLaunchTemplate"]["Properties"]
                         ["LaunchTemplateData"]["IamInstanceProfile"], {"Name": ref("InstanceProfileName")})
