import json
from pathlib import Path
import unittest


_DEPLOY = Path(__file__).resolve().parents[1] / "deploy/aws"


def ref(name):
    return {"Ref": name}


class PilotComputeTests(unittest.TestCase):
    def setUp(self):
        self.template = json.loads((_DEPLOY / "pilot-compute.json").read_text())
        self.resources = self.template["Resources"]
        self.launch = self.properties("PilotLaunchTemplate")["LaunchTemplateData"]

    def properties(self, name):
        return self.resources[name]["Properties"]

    def test_only_one_instance_and_its_storage_and_launch_configuration(self):
        self.assertCountEqual([resource["Type"] for resource in self.resources.values()], [
            "AWS::EC2::LaunchTemplate", "AWS::EC2::Instance", "AWS::EC2::Volume",
            "AWS::EC2::VolumeAttachment",
        ])
        self.assertEqual(self.properties("PilotInstance"), {
            "AvailabilityZone": ref("AvailabilityZone"),
            "LaunchTemplate": {
                "LaunchTemplateId": ref("PilotLaunchTemplate"),
                "Version": {"Fn::GetAtt": ["PilotLaunchTemplate", "LatestVersionNumber"]},
            },
        })
        self.assertEqual(set(self.launch), {
            "ImageId", "InstanceType", "IamInstanceProfile", "NetworkInterfaces", "MetadataOptions",
        })
        self.assertEqual(self.launch["ImageId"], ref("PilotAmiId"))
        self.assertEqual(self.launch["InstanceType"], ref("ArmInstanceType"))
        self.assertEqual(self.launch["IamInstanceProfile"], {"Name": ref("InstanceProfileName")})

    def test_launch_uses_only_the_private_subnet_and_pilot_group(self):
        self.assertEqual(self.launch["NetworkInterfaces"], [{
            "DeviceIndex": 0, "AssociatePublicIpAddress": False, "DeleteOnTermination": True,
            "SubnetId": ref("PrivateSubnetId"), "Groups": [ref("PilotInstanceSecurityGroupId")],
        }])
        network = json.loads((_DEPLOY / "pilot-network.json").read_text())
        subnet = network["Resources"]["PrivateSubnet"]["Properties"]
        self.assertFalse(subnet["MapPublicIpOnLaunch"])
        self.assertFalse(subnet["AssignIpv6AddressOnCreation"])
        self.assertNotIn("Ipv6CidrBlock", subnet)
        for name in ("PrivateSubnetId", "PilotInstanceSecurityGroupId", "AvailabilityZone"):
            self.assertIn(name, network["Outputs"])
            self.assertIn(name, self.template["Parameters"])

    def test_requires_imdsv2_and_disables_ipv6_metadata(self):
        self.assertEqual(self.launch["MetadataOptions"], {
            "HttpEndpoint": "enabled", "HttpTokens": "required",
            "HttpPutResponseHopLimit": 1, "HttpProtocolIpv6": "disabled",
        })

    def test_compute_inputs_match_network_output_targets_and_report_actual_az(self):
        network = json.loads((_DEPLOY / "pilot-network.json").read_text())
        outputs = network["Outputs"]
        self.assertEqual(outputs["PrivateSubnetId"]["Value"], ref("PrivateSubnet"))
        self.assertEqual(outputs["PilotInstanceSecurityGroupId"]["Value"], ref("PilotInstanceSecurityGroup"))
        subnet = network["Resources"]["PrivateSubnet"]["Properties"]
        group = network["Resources"]["PilotInstanceSecurityGroup"]["Properties"]
        self.assertEqual(subnet["VpcId"], group["VpcId"])
        self.assertEqual(subnet["AvailabilityZone"], outputs["AvailabilityZone"]["Value"])
        self.assertEqual(self.properties("PilotInstance")["AvailabilityZone"], outputs["AvailabilityZone"]["Value"])
        self.assertEqual(self.template["Outputs"]["AvailabilityZone"]["Value"],
                         self.properties("PilotDataVolume")["AvailabilityZone"])

    def test_separate_encrypted_retained_data_volume_uses_instance_az(self):
        volume = self.resources["PilotDataVolume"]
        self.assertEqual(volume["DeletionPolicy"], "Retain")
        self.assertEqual(volume["UpdateReplacePolicy"], "Retain")
        self.assertEqual(volume["Properties"], {
            "AvailabilityZone": {"Fn::GetAtt": ["PilotInstance", "AvailabilityZone"]},
            "Encrypted": True, "VolumeType": "gp3", "Size": ref("DataVolumeSizeGiB"),
        })
        self.assertEqual(self.properties("PilotDataVolumeAttachment"), {
            "Device": "/dev/sdf", "InstanceId": ref("PilotInstance"), "VolumeId": ref("PilotDataVolume"),
        })

    def test_explicit_arm64_image_and_approved_parameters(self):
        params = self.template["Parameters"]
        self.assertEqual(set(params), {
            "PilotAmiId", "ArmInstanceType", "InstanceProfileName", "PrivateSubnetId",
            "PilotInstanceSecurityGroupId", "AvailabilityZone", "DataVolumeSizeGiB",
        })
        self.assertTrue(all("Default" not in p for p in params.values()))
        self.assertEqual(params["PilotAmiId"]["Type"], "AWS::EC2::Image::Id")
        self.assertCountEqual(params["ArmInstanceType"]["AllowedValues"], [
            "t4g.micro", "t4g.small", "t4g.medium",
        ])
        self.assertRegex("eu-west-1a", params["AvailabilityZone"]["AllowedPattern"])
        self.assertNotRegex("eu-west-2a", params["AvailabilityZone"]["AllowedPattern"])
