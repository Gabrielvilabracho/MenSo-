import json
from pathlib import Path
import re
import unittest


_DEPLOY = Path(__file__).resolve().parents[1] / "deploy/aws"
_TEMPLATE = _DEPLOY / "pilot-backups.json"
_BUCKET = {"Fn::GetAtt": ["BackupBucket", "Arn"]}
_OBJECTS = {"Fn::Sub": "${BackupBucket.Arn}/*"}
_COPIES = {"Fn::Sub": "${BackupBucket.Arn}/${BackupPrefix}/*"}


def ref(name):
    return {"Ref": name}


class PilotBackupTests(unittest.TestCase):
    def setUp(self):
        self.template = json.loads(_TEMPLATE.read_text())
        resources = self.template["Resources"]
        self.bucket = resources["BackupBucket"]
        self.policy = resources["BackupBucketPolicy"]

    def test_only_retained_private_bucket_and_policy_with_sse_s3(self):
        self.assertCountEqual(
            [resource["Type"] for resource in self.template["Resources"].values()],
            ["AWS::S3::Bucket", "AWS::S3::BucketPolicy"],
        )
        for resource in (self.bucket, self.policy):
            self.assertEqual(resource["DeletionPolicy"], "Retain")
            self.assertEqual(resource["UpdateReplacePolicy"], "Retain")
        props = self.bucket["Properties"]
        self.assertEqual(props["BucketName"], ref("BackupBucketName"))
        self.assertEqual(props["PublicAccessBlockConfiguration"], dict.fromkeys((
            "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets",
        ), True))
        self.assertEqual(props["BucketEncryption"], {"ServerSideEncryptionConfiguration": [{
            "ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"},
        }]})
        self.assertEqual(props["OwnershipControls"], {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]})

    def test_only_backup_prefix_expires_after_14_days(self):
        props = self.bucket["Properties"]
        self.assertNotIn("VersioningConfiguration", props)
        self.assertEqual(props["LifecycleConfiguration"], {"Rules": [{
            "Id": "ExpirePilotBackups",
            "Prefix": {"Fn::Sub": "${BackupPrefix}/"},
            "Status": "Enabled",
            "ExpirationInDays": 14,
        }]})

    def test_network_handoff_and_explicit_distinct_role_parameters(self):
        parameters = self.template["Parameters"]
        self.assertEqual(set(parameters), {
            "BackupBucketName", "BackupPrefix", "S3EndpointId", "BackupWriterRoleArn", "BackupRestoreRoleArn",
        })
        self.assertTrue(all(p["Type"] == "String" and "Default" not in p for p in parameters.values()))
        network = json.loads((_DEPLOY / "pilot-network.json").read_text())
        for name in ("BackupBucketName", "BackupPrefix"):
            self.assertEqual(parameters[name]["AllowedPattern"], network["Parameters"][name]["AllowedPattern"])
        self.assertIsNotNone(re.fullmatch(parameters["S3EndpointId"]["AllowedPattern"], "vpce-0123456789abcdef0"))
        self.assertIsNone(re.fullmatch(parameters["S3EndpointId"]["AllowedPattern"], "*"))
        for name in ("BackupWriterRoleArn", "BackupRestoreRoleArn"):
            pattern = parameters[name]["AllowedPattern"]
            self.assertIsNotNone(re.fullmatch(pattern, "arn:aws:iam::111122223333:role/pilot/fixture"))
            for invalid in ("*", "arn:aws:iam::111122223333:root", "arn:aws:iam::111122223333:role/*"):
                self.assertIsNone(re.fullmatch(pattern, invalid))
        (assertion,) = self.template["Rules"]["DistinctBackupRoles"]["Assertions"]
        self.assertEqual(assertion["Assert"], {"Fn::Not": [{"Fn::Equals": [
            ref("BackupWriterRoleArn"), ref("BackupRestoreRoleArn"),
        ]}]})

    def test_policy_enforces_tls_endpoint_and_conditional_writes(self):
        props = self.policy["Properties"]
        self.assertEqual(props["Bucket"], ref("BackupBucket"))
        self.assertEqual(props["PolicyDocument"]["Version"], "2012-10-17")
        rules = {rule["Sid"]: rule for rule in props["PolicyDocument"]["Statement"]}
        self.assertEqual(rules["DenyInsecureTransport"], {
            "Sid": "DenyInsecureTransport", "Effect": "Deny", "Principal": "*", "Action": "s3:*",
            "Resource": [_BUCKET, _OBJECTS], "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        })
        for sid, scope, operator, context in (
            ("DenyWriterOutsideEndpoint", _OBJECTS, "StringNotEquals",
             {"aws:SourceVpce": ref("S3EndpointId")}),
            ("DenyUnconditionalBackupPut", _COPIES, "StringNotEquals", {"s3:if-none-match": "*"}),
        ):
            expected = {operator: context}
            if sid == "DenyWriterOutsideEndpoint":
                expected["ArnEquals"] = {"aws:PrincipalArn": ref("BackupWriterRoleArn")}
            self.assertEqual(rules[sid], {
                "Sid": sid, "Effect": "Deny", "Principal": "*", "Action": "s3:PutObject",
                "Resource": scope, "Condition": expected,
            })

    def test_writer_and_restorer_have_only_their_own_access(self):
        statements = self.policy["Properties"]["PolicyDocument"]["Statement"]
        self.assertCountEqual([rule["Sid"] for rule in statements], [
            "DenyInsecureTransport", "DenyWriterOutsideEndpoint", "DenyUnconditionalBackupPut",
            "DenyWriterNonPut", "DenyRestoreNonGet", "DenyPilotRolesOutsidePrefix",
            "AllowBackupPut", "AllowBackupRestore",
        ])
        rules = {rule["Sid"]: rule for rule in statements}
        for sid, role, action in (
            ("DenyWriterNonPut", "BackupWriterRoleArn", "s3:PutObject"),
            ("DenyRestoreNonGet", "BackupRestoreRoleArn", "s3:GetObject"),
        ):
            self.assertEqual(rules[sid], {
                "Sid": sid, "Effect": "Deny", "Principal": "*", "NotAction": action,
                "Resource": [_BUCKET, _OBJECTS], "Condition": {"ArnEquals": {"aws:PrincipalArn": ref(role)}},
            })
        self.assertEqual(rules["DenyPilotRolesOutsidePrefix"], {
            "Sid": "DenyPilotRolesOutsidePrefix", "Effect": "Deny", "Principal": "*",
            "Action": ["s3:PutObject", "s3:GetObject"], "NotResource": _COPIES,
            "Condition": {"ArnEquals": {"aws:PrincipalArn": [ref("BackupWriterRoleArn"), ref("BackupRestoreRoleArn")]}},
        })
        self.assertEqual(rules["AllowBackupPut"], {
            "Sid": "AllowBackupPut", "Effect": "Allow", "Principal": {"AWS": ref("BackupWriterRoleArn")},
            "Action": "s3:PutObject", "Resource": _COPIES,
            "Condition": {"StringEquals": {"aws:SourceVpce": ref("S3EndpointId"), "s3:if-none-match": "*"}},
        })
        self.assertEqual(rules["AllowBackupRestore"], {
            "Sid": "AllowBackupRestore", "Effect": "Allow", "Principal": {"AWS": ref("BackupRestoreRoleArn")},
            "Action": "s3:GetObject", "Resource": _COPIES,
        })
