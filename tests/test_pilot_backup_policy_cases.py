from fnmatch import fnmatchcase
import json
from pathlib import Path
import unittest


class PilotBackupPolicyCases(unittest.TestCase):
    def test_writer_and_restore_request_boundaries(self):
        root = Path(__file__).resolve().parents[1]
        template = json.loads((root / "deploy/aws/pilot-backups.json").read_text())
        policy = template["Resources"]["BackupBucketPolicy"]["Properties"]["PolicyDocument"]
        bucket = "arn:aws:s3:::menso-pilot-control"
        writer = "arn:aws:iam::111122223333:role/pilot/writer"
        restore = "arn:aws:iam::444455556666:role/recovery/reader"
        endpoint = "vpce-0123456789abcdef0"
        prefix = "pilot/daily"
        values = {
            "BackupPrefix": prefix, "BackupWriterRoleArn": writer,
            "BackupRestoreRoleArn": restore, "S3EndpointId": endpoint, "BackupBucket.Arn": bucket,
        }

        def resolve(value):
            if isinstance(value, list):
                return [resolve(item) for item in value]
            if not isinstance(value, dict):
                return value
            if "Ref" in value:
                return values[value["Ref"]]
            if "Fn::GetAtt" in value:
                return values[".".join(value["Fn::GetAtt"])]
            if "Fn::Sub" in value:
                result = value["Fn::Sub"]
                for key, replacement in values.items():
                    result = result.replace("${" + key + "}", replacement)
                return result
            return {key: resolve(item) for key, item in value.items()}

        def as_list(value):
            return value if isinstance(value, list) else [value]

        statements = resolve(policy)["Statement"]

        def decide(action, resource, role, **context):
            # Model only the policy elements used here, not effective AWS permissions.
            context["aws:PrincipalArn"] = role
            effects = set()
            for rule in statements:
                principal = rule["Principal"]
                if principal != "*" and role not in as_list(principal["AWS"]):
                    continue
                for key, actual in (("Action", action), ("Resource", resource)):
                    negated = key not in rule
                    patterns = as_list(rule["Not" + key if negated else key])
                    if any(fnmatchcase(actual, p) for p in patterns) == negated:
                        break
                else:
                    checks = []
                    for op, conditions in rule.get("Condition", {}).items():
                        self.assertIn(op, ("ArnEquals", "StringEquals", "StringNotEquals", "Bool"))
                        checks.extend((context.get(k) in as_list(v)) != (op == "StringNotEquals")
                                      for k, v in conditions.items())
                    if all(checks):
                        effects.add(rule["Effect"])
            return "Deny" if "Deny" in effects else "Allow" if "Allow" in effects else "ImplicitDeny"

        obj = f"{bucket}/{prefix}/copy.sqlite3"
        adjacent = f"{bucket}/{prefix}-old/copy.sqlite3"
        tls = {"aws:SecureTransport": "true"}
        header = {"s3:if-none-match": "*"}
        route = {"aws:SourceVpce": endpoint}
        valid = tls | header | route
        put, get, listing, delete = ("s3:" + s for s in ("PutObject", "GetObject", "ListBucket", "DeleteObject"))
        cases = [
            (put, obj, writer, valid, "Allow"),
            (put, obj, writer, tls | header, "Deny"),
            (put, obj, writer, tls | route, "Deny"),
            (put, obj, writer, valid | {"s3:if-none-match": '"etag"'}, "Deny"),
            (put, adjacent, writer, valid, "Deny"),
            (put, obj, writer, valid | {"aws:SecureTransport": "false"}, "Deny"),
            (get, obj, restore, tls, "Allow"),
            (get, adjacent, restore, tls, "Deny"),
            (put, obj, restore, valid, "Deny"),
            (get, obj, writer, tls, "Deny"),
            *((a, r, role, tls, "Deny") for role in (writer, restore)
              for a, r in ((listing, bucket), (delete, obj))),
        ]
        for action, resource, role, context, expected in cases:
            with self.subTest(action=action, resource=resource, role=role, context=context):
                self.assertEqual(decide(action, resource, role, **context), expected)
