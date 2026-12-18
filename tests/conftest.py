import json
import sys
import pathlib
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "src"))

REGION = "us-west-2"
BUCKET = "mav-sftpfile-s3-1"
PREFIX = "sftpfileuser1/"
CERT_PARAM = "/rocket-sharepointsync/entra-cert"
ENV = {
    "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": REGION,
    "BUCKET": BUCKET, "SOURCE_PREFIX": PREFIX, "LEDGER_TABLE": "ledger", "CERT_PARAM": CERT_PARAM,
    "TENANT_ID": "tenant", "CLIENT_ID": "client", "SP_DRIVE_ID": "b!drive-id",
    "SP_FOLDER_ITEM_ID": "FOLDERID", "LEASE_SECONDS": "600",
}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


class FakeContext:
    """Lambda context with a controllable remaining time."""

    def __init__(self, ms=300_000):
        self.ms = ms

    def get_remaining_time_in_millis(self):
        return self.ms


@pytest.fixture
def ctx():
    return FakeContext()


def cert_value(days_left=365):
    not_after = (datetime.now(timezone.utc) + timedelta(days=days_left)).isoformat()
    return json.dumps({"private_key_pem": "PEM", "thumbprint_sha1": "AB",
                       "thumbprint_sha256": "CD", "not_after": not_after}, separators=(",", ":"))


@pytest.fixture
def aws():
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        ddb = boto3.resource("dynamodb", region_name=REGION)
        ddb.create_table(TableName="ledger", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "s3Key", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "s3Key", "AttributeType": "S"}])
        ssm = boto3.client("ssm", region_name=REGION)
        ssm.put_parameter(Name=CERT_PARAM, Value=cert_value(), Type="SecureString")
        from sync import app, auth
        app._clients.clear()
        auth.reset()
        yield {"s3": s3, "ddb": ddb, "ssm": ssm, "table": ddb.Table("ledger")}
        auth.reset()


def put(aws, name, body=b"data"):
    aws["s3"].put_object(Bucket=BUCKET, Key=PREFIX + name, Body=body)
    return PREFIX + name
