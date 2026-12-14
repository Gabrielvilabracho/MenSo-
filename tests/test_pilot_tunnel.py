import json
from pathlib import Path
import re
import unittest


_DEPLOY = Path(__file__).resolve().parents[1] / "deploy/aws"
_INSTANCE = "i-0123456789abcdef0"
_OTHER = "i-0987654321abcdef0"
_DOCUMENT = "fixture-MensoPort"
_OWNER = "AROAEXAMPLE:pilot-operator"
_CHECK = "ssm:SessionDocumentAccessCheck"
_OWNER_TAG = "ssm:resourceTag/aws:ssmmessages:session-id"
_TARGET_TAG = "ssm:resourceTag/aws:ssmmessages:target-id"


class PilotTunnelTests(unittest.TestCase):
    def setUp(self):
        self.template = json.loads((_DEPLOY / "pilot-tunnel.json").read_text())
        resources = self.template["Resources"]
        self.document = resources["MensoPortDocument"]["Properties"]
        self.role = resources["TunnelOperatorRole"]["Properties"]
        (policy,) = self.role["Policies"]
        self.statements = policy["PolicyDocument"]["Statement"]

    def test_role_trusts_one_explicit_principal_and_only_grants_tunnel_actions(self):
        self.assertCountEqual([resource["Type"] for resource in self.template["Resources"].values()],
                              ["AWS::SSM::Document", "AWS::IAM::Role"])
        self.assertEqual(set(self.role), {"AssumeRolePolicyDocument", "Policies"})
        self.assertEqual(self.role["AssumeRolePolicyDocument"], {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Principal": {"AWS": {"Ref": "OperatorPrincipalArn"}},
                           "Action": "sts:AssumeRole"}],
        })
        parameters = self.template["Parameters"]
        self.assertEqual(set(parameters), {"OperatorPrincipalArn", "PilotInstanceId"})
        self.assertTrue(all("Default" not in p for p in parameters.values()))
        pattern = parameters["OperatorPrincipalArn"]["AllowedPattern"]
        for allowed in ("role/path/PilotOperator", "user/PilotOperator"):
            self.assertRegex(f"arn:aws:iam::111122223333:{allowed}", pattern)
        for denied in ("root", "role/pilot*", "role/", "user/"):
            self.assertNotRegex(f"arn:aws:iam::111122223333:{denied}", pattern)
        self.assertCountEqual(
            [action for s in self.statements for action in as_list(s["Action"])],
            ["ssm:StartSession", "ssm:StartSession", "ssmmessages:OpenDataChannel", "ssm:TerminateSession"],
        )

    def test_document_exposes_only_local_port_and_keeps_remote_port_fixed(self):
        self.assertEqual(self.document["DocumentType"], "Session")
        self.assertEqual(self.document["DocumentFormat"], "JSON")
        content = self.document["Content"]
        self.assertEqual(set(content), {"schemaVersion", "description", "sessionType", "parameters", "properties"})
        self.assertEqual((content["schemaVersion"], content["sessionType"]), ("1.0", "Port"))
        self.assertEqual(content["properties"], {"portNumber": "8000", "localPortNumber": "{{ localPortNumber }}"})
        self.assertEqual(set(content["parameters"]), {"localPortNumber"})
        local = content["parameters"]["localPortNumber"]
        self.assertEqual((local["type"], local["default"]), ("String", "8000"))
        for port in ("1", "8000", "65535"):
            self.assertRegex(port, local["allowedPattern"])
        for port in ("0", "65536", "8000;id"):
            self.assertNotRegex(port, local["allowedPattern"])
        for field in ("portNumber", "host"):
            self.assertNotIn(field, content["parameters"])

    def test_start_requires_the_pilot_instance_and_explicit_approved_document(self):
        instance = "arn:aws:ec2:eu-west-1:111122223333:instance/"
        doc = "arn:aws:ssm:eu-west-1:111122223333:document/"
        cases = [
            (_INSTANCE, _DOCUMENT, "true", True),
            (_INSTANCE, "SSM-SessionManagerRunShell", None, False),
            (_INSTANCE, "SSM-SessionManagerRunShell", "true", False),
            (_INSTANCE, "AWS-StartSSHSession", "true", False),
            (_INSTANCE, "AWS-StartPortForwardingSessionToRemoteHost", "true", False),
            (_INSTANCE, f"{_DOCUMENT}-other", "true", False),
            (_INSTANCE, _DOCUMENT, "false", False),
            (_OTHER, _DOCUMENT, "true", False),
        ]
        for target, document, check, expected in cases:
            with self.subTest(target=target, document=document, check=check):
                context = {} if check is None else {_CHECK: check}
                self.assertEqual(all(self.allows("ssm:StartSession", arn, context) for arn in
                                     (instance + target, doc + document)), expected)
        # Also model a request that does not reach document authorization at all.
        self.assertFalse(self.allows("ssm:StartSession", instance + _INSTANCE, {}))

    def test_open_and_terminate_only_own_sessions_on_the_pilot(self):
        session = "arn:aws:ssm:eu-west-1:111122223333:session/pilot-example"
        for action in ("ssmmessages:OpenDataChannel", "ssm:TerminateSession"):
            with self.subTest(action=action):
                self.assertTrue(self.allows(action, session, {_OWNER_TAG: _OWNER, _TARGET_TAG: _INSTANCE}))
                self.assertFalse(self.allows(action, session, {_OWNER_TAG: "AROAOTHER:pilot", _TARGET_TAG: _INSTANCE}))
                self.assertFalse(self.allows(action, session, {_OWNER_TAG: _OWNER, _TARGET_TAG: _OTHER}))
                self.assertFalse(self.allows(action, session, {_TARGET_TAG: _INSTANCE}))
                self.assertFalse(self.allows(action, session, {_OWNER_TAG: _OWNER}))
        self.assertFalse(self.allows("ssm:ResumeSession", session, {_OWNER_TAG: _OWNER, _TARGET_TAG: _INSTANCE}))

    def allows(self, action, resource, context):
        """Evaluate only the operators used by this fixture; not an AWS simulator."""
        values = {"AWS::Partition": "aws", "AWS::Region": "eu-west-1", "AWS::AccountId": "111122223333",
                  "PilotInstanceId": _INSTANCE, "MensoPortDocument": _DOCUMENT, "aws:userid": _OWNER}

        def resolve(value):
            if isinstance(value, dict):
                if "Ref" in value:
                    return values[value["Ref"]]
                return re.sub(r"\$\{([^}]+)}", lambda m: values[m[1]], value["Fn::Sub"])
            return _OWNER if value == "${aws:userid}" else value

        for rule in self.statements:
            self.assertEqual(rule["Effect"], "Allow")
            pattern = re.escape(resolve(rule["Resource"])).replace(r"\*", ".*")
            if action in as_list(rule["Action"]) and re.fullmatch(pattern, resource):
                condition = rule.get("Condition", {})
                self.assertLessEqual(set(condition), {"Bool", "StringEquals"})
                if all(context.get(key) == resolve(expected)
                       for terms in condition.values() for key, expected in terms.items()):
                    return True
        return False


def as_list(value):
    return value if isinstance(value, list) else [value]
