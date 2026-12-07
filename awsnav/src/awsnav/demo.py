"""In-process fake AWS (moto) seeded with a small, interlinked environment.

Used by `awsnav --demo` and the tests, so the whole real boto3 path runs offline.
"""

from __future__ import annotations

import io
import json
import os
import time
import zipfile
from contextlib import contextmanager

import boto3

REGION = "us-east-1"


def _tags(name: str, **extra: str) -> list[dict]:
    return [{"Key": "Name", "Value": name}] + [{"Key": k, "Value": v} for k, v in extra.items()]


def _spec(rtype: str, name: str, **extra: str) -> list[dict]:
    return [{"ResourceType": rtype, "Tags": _tags(name, **extra)}]


def seed(session: boto3.Session) -> dict:
    ec2 = session.client("ec2")
    elb = session.client("elbv2")
    ids: dict = seed_iam(session)

    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16", TagSpecifications=_spec("vpc", "prod", env="prod"))["Vpc"]["VpcId"]
    ids["vpc"] = vpc
    subnets = []
    for i, az in enumerate(["a", "b"]):
        sn = ec2.create_subnet(
            VpcId=vpc,
            CidrBlock=f"10.0.{i}.0/24",
            AvailabilityZone=f"{REGION}{az}",
            TagSpecifications=_spec("subnet", f"prod-public-{az}"),
        )["Subnet"]["SubnetId"]
        subnets.append(sn)
    ids["subnets"] = subnets

    web_sg = ec2.create_security_group(GroupName="web", Description="Public HTTP", VpcId=vpc)["GroupId"]
    app_sg = ec2.create_security_group(GroupName="app", Description="App servers", VpcId=vpc)["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=web_sg,
        IpPermissions=[{"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}],
    )
    ec2.authorize_security_group_ingress(
        GroupId=app_sg,
        IpPermissions=[{"IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080, "UserIdGroupPairs": [{"GroupId": web_sg}]}],
    )
    ids["web_sg"], ids["app_sg"] = web_sg, app_sg

    user_data = "#!/bin/bash\nyum install -y nginx\nsystemctl enable --now nginx\n"
    instances = []
    for i, sn in enumerate(subnets):
        inst = ec2.run_instances(
            ImageId="ami-12c6146b",
            InstanceType="t3.micro",
            MinCount=1,
            MaxCount=1,
            SubnetId=sn,
            SecurityGroupIds=[app_sg],
            UserData=user_data,
            IamInstanceProfile={"Arn": ids["profile"]},
            TagSpecifications=_spec("instance", f"app-{i + 1}", role="app"),
        )["Instances"][0]["InstanceId"]
        instances.append(inst)
    ids["instances"] = instances

    vol = ec2.create_volume(Size=50, AvailabilityZone=f"{REGION}a", VolumeType="gp3",
                            TagSpecifications=_spec("volume", "app-1-data"))["VolumeId"]
    ec2.attach_volume(VolumeId=vol, InstanceId=instances[0], Device="/dev/sdf")
    ids["volume"] = vol

    lb = elb.create_load_balancer(Name="prod-web", Subnets=subnets, SecurityGroups=[web_sg], Type="application",
                                  Tags=[{"Key": "env", "Value": "prod"}])["LoadBalancers"][0]["LoadBalancerArn"]
    tg = elb.create_target_group(Name="app", Protocol="HTTP", Port=8080, VpcId=vpc, TargetType="instance",
                                 Tags=[{"Key": "env", "Value": "prod"}])["TargetGroups"][0]["TargetGroupArn"]
    elb.register_targets(TargetGroupArn=tg, Targets=[{"Id": i, "Port": 8080} for i in instances])
    listener = elb.create_listener(LoadBalancerArn=lb, Protocol="HTTP", Port=80,
                                   DefaultActions=[{"Type": "forward", "TargetGroupArn": tg}])["Listeners"][0]["ListenerArn"]
    elb.create_rule(
        ListenerArn=listener,
        Priority=10,
        Conditions=[{"Field": "path-pattern", "Values": ["/api/*"]}],
        Actions=[{"Type": "forward", "TargetGroupArn": tg}],
    )
    ids.update(lb=lb, tg=tg, listener=listener)
    ids.update(seed_acm(session, ids))
    ids.update(seed_s3(session))
    ids.update(seed_kms(session, ids))
    ids.update(seed_lambda(session, ids))
    ids.update(seed_secrets(session, ids))
    ids.update(seed_ecs(session, ids))
    ids.update(seed_dynamodb(session, ids))
    ids.update(seed_elasticache(session, ids))
    ids.update(seed_cloudfront(session, ids))
    return ids


def _policy(*statements: dict) -> str:
    return json.dumps({"Version": "2012-10-17", "Statement": list(statements)})


def _trust(service: str) -> str:
    return _policy({"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole"})


AWS_POLICY = "arn:aws:iam::aws:policy/"


def seed_iam(session: boto3.Session) -> dict:
    iam = session.client("iam")

    # A customer-managed policy with two versions (v2 is the default), also used as a boundary.
    table_rw = iam.create_policy(
        PolicyName="orders-table-rw", Path="/app/", Description="Read/write the orders table",
        PolicyDocument=_policy({"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem"],
                                "Resource": "arn:aws:dynamodb:us-east-1:123456789012:table/orders"}),
        Tags=[{"Key": "team", "Value": "orders"}])["Policy"]["Arn"]
    iam.create_policy_version(PolicyArn=table_rw, SetAsDefault=True, PolicyDocument=_policy(
        {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"],
         "Resource": "arn:aws:dynamodb:us-east-1:123456789012:table/orders"}))
    boundary = iam.create_policy(PolicyName="dev-boundary", PolicyDocument=_policy(
        {"Effect": "Allow", "Action": ["s3:*", "dynamodb:*", "logs:*"], "Resource": "*"}))["Policy"]["Arn"]

    # Roles: Lambda execution (managed + AWS-managed + inline + boundary), EC2 app servers.
    lambda_role = iam.create_role(RoleName="lambda-exec", AssumeRolePolicyDocument=_trust("lambda.amazonaws.com"),
                                  Description="Runs the orders functions",
                                  Tags=[{"Key": "team", "Value": "orders"}])["Role"]["Arn"]
    iam.attach_role_policy(RoleName="lambda-exec", PolicyArn=table_rw)
    iam.attach_role_policy(RoleName="lambda-exec", PolicyArn=AWS_POLICY + "service-role/AWSLambdaBasicExecutionRole")
    iam.put_role_policy(RoleName="lambda-exec", PolicyName="send-to-dlq", PolicyDocument=_policy(
        {"Effect": "Allow", "Action": "sqs:SendMessage", "Resource": "arn:aws:sqs:us-east-1:123456789012:orders-failed"}))
    iam.put_role_permissions_boundary(RoleName="lambda-exec", PermissionsBoundary=boundary)

    iam.create_role(RoleName="app-server", AssumeRolePolicyDocument=_trust("ec2.amazonaws.com"), MaxSessionDuration=7200)
    iam.attach_role_policy(RoleName="app-server", PolicyArn=AWS_POLICY + "AmazonSSMManagedInstanceCore")
    profile = iam.create_instance_profile(InstanceProfileName="app-server")["InstanceProfile"]["Arn"]
    iam.add_role_to_instance_profile(InstanceProfileName="app-server", RoleName="app-server")

    # Users and groups: alice (developer, console + MFA), bob (admin), ci-bot (keys + inline policy).
    iam.create_group(GroupName="developers")
    iam.attach_group_policy(GroupName="developers", PolicyArn=AWS_POLICY + "ReadOnlyAccess")
    iam.attach_group_policy(GroupName="developers", PolicyArn=table_rw)
    iam.put_group_policy(GroupName="developers", PolicyName="assume-app-roles", PolicyDocument=_policy(
        {"Effect": "Allow", "Action": "sts:AssumeRole", "Resource": "arn:aws:iam::123456789012:role/app-*"}))
    iam.create_group(GroupName="admins")
    iam.attach_group_policy(GroupName="admins", PolicyArn=AWS_POLICY + "AdministratorAccess")

    iam.create_user(UserName="alice", Tags=[{"Key": "team", "Value": "orders"}])  # (moto can't set user boundaries)
    iam.add_user_to_group(UserName="alice", GroupName="developers")
    iam.create_login_profile(UserName="alice", Password="Demo-passw0rd!", PasswordResetRequired=True)
    mfa = iam.create_virtual_mfa_device(VirtualMFADeviceName="alice")["VirtualMFADevice"]["SerialNumber"]
    iam.enable_mfa_device(UserName="alice", SerialNumber=mfa, AuthenticationCode1="123456", AuthenticationCode2="654321")
    alice_key = iam.create_access_key(UserName="alice")["AccessKey"]["AccessKeyId"]

    iam.create_user(UserName="bob")
    iam.add_user_to_group(UserName="bob", GroupName="admins")
    iam.add_user_to_group(UserName="bob", GroupName="developers")

    iam.create_user(UserName="ci-bot", Path="/service/")
    ci_keys = [iam.create_access_key(UserName="ci-bot")["AccessKey"]["AccessKeyId"] for _ in range(2)]
    iam.update_access_key(UserName="ci-bot", AccessKeyId=ci_keys[0], Status="Inactive")
    iam.put_user_policy(UserName="ci-bot", PolicyName="deploy-assets", PolicyDocument=_policy(
        {"Effect": "Allow", "Action": ["s3:PutObject", "s3:DeleteObject"], "Resource": "arn:aws:s3:::prod-assets-demo/*"}))

    return {"lambda_role": lambda_role, "profile": profile, "table_rw": table_rw, "boundary": boundary,
            "mfa": mfa, "alice_key": alice_key, "ci_keys": ci_keys}


def _self_signed(cn: str, issuer_cn: str | None = None, issuer_key=None):
    """A PEM certificate and key for `cn`, signed by `issuer_key` (self-signed without one)."""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    name = lambda n: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, n)])  # noqa: E731
    builder = (x509.CertificateBuilder().subject_name(name(cn)).issuer_name(name(issuer_cn or cn))
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=365)))
    if issuer_key is None:
        builder = builder.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    else:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(cn)]), critical=False)
    cert = builder.sign(issuer_key or key, hashes.SHA256())
    pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                serialization.NoEncryption())
    return pem, key_pem, key


def seed_acm(session: boto3.Session, ids: dict) -> dict:
    acm = session.client("acm")
    elb = session.client("elbv2")

    # api.example.com: requested from ACM, DNS validation still pending (no certificate body yet).
    requested = acm.request_certificate(DomainName="api.example.com", ValidationMethod="DNS",
                                        SubjectAlternativeNames=["api.example.com", "*.api.example.com"],
                                        Tags=[{"Key": "team", "Value": "orders"}])["CertificateArn"]

    # www.example.com: imported with a chain, served by an HTTPS listener on prod-web.
    ca_pem, _, ca_key = _self_signed("Demo Root CA")
    pem, key_pem, _ = _self_signed("www.example.com", "Demo Root CA", ca_key)
    imported = acm.import_certificate(Certificate=pem, PrivateKey=key_pem, CertificateChain=ca_pem,
                                      Tags=[{"Key": "env", "Value": "prod"}])["CertificateArn"]
    https = elb.create_listener(LoadBalancerArn=ids["lb"], Protocol="HTTPS", Port=443,
                                Certificates=[{"CertificateArn": imported}],
                                DefaultActions=[{"Type": "forward", "TargetGroupArn": ids["tg"]}])["Listeners"][0]
    return {"cert_requested": requested, "cert_imported": imported, "https_listener": https["ListenerArn"]}


def seed_kms(session: boto3.Session, ids: dict) -> dict:
    kms = session.client("kms")

    # orders-data: symmetric, rotating yearly, granted to the Lambda role; encrypts a secret and a function.
    data = kms.create_key(Description="Orders data at rest", Tags=[{"TagKey": "team", "TagValue": "orders"}])["KeyMetadata"]
    kms.create_alias(AliasName="alias/orders-data", TargetKeyId=data["KeyId"])
    kms.enable_key_rotation(KeyId=data["KeyId"], RotationPeriodInDays=365)
    kms.create_grant(KeyId=data["KeyId"], GranteePrincipal=ids["lambda_role"], Name="orders-api-decrypt",
                     Operations=["Decrypt", "GenerateDataKey"])

    # release-signing: asymmetric, so rotation is "not supported".
    signing = kms.create_key(Description="Release artifact signing", KeySpec="RSA_2048",
                             KeyUsage="SIGN_VERIFY")["KeyMetadata"]
    kms.create_alias(AliasName="alias/release-signing", TargetKeyId=signing["KeyId"])

    return {"data_key": data["Arn"], "data_key_id": data["KeyId"], "signing_key": signing["Arn"]}


def seed_secrets(session: boto3.Session, ids: dict) -> dict:
    sm = session.client("secretsmanager")
    lam = session.client("lambda")

    rotator = lam.create_function(
        FunctionName="secrets-rotator", Runtime="python3.12", Role=ids["lambda_role"], Handler="app.handler",
        Code={"ZipFile": _zip({"app.py": "def handler(event, context):\n    pass\n"})},
        Description="Rotates the orders database password")["FunctionArn"]

    # prod/orders/db: JSON, customer key, rotated by a function every 30 days.
    db = sm.create_secret(Name="prod/orders/db", Description="Orders database credentials", KmsKeyId=ids["data_key"],
                          SecretString=json.dumps({"username": "orders_app", "password": "demo-only-not-real",
                                                   "host": "orders.cluster-demo.us-east-1.rds.amazonaws.com",
                                                   "port": 5432}),
                          Tags=[{"Key": "team", "Value": "orders"}])["ARN"]
    sm.rotate_secret(SecretId=db, RotationLambdaARN=rotator, RotationRules={"AutomaticallyAfterDays": 30},
                     RotateImmediately=False)

    # prod/payments/api-key: plain string, default key, two versions, a resource policy.
    api_key = sm.create_secret(Name="prod/payments/api-key", SecretString="pk_demo_old")["ARN"]
    sm.put_secret_value(SecretId=api_key, SecretString="pk_demo_new")
    sm.put_resource_policy(SecretId=api_key, ResourcePolicy=_policy(
        {"Effect": "Allow", "Principal": {"AWS": ids["lambda_role"]}, "Action": "secretsmanager:GetSecretValue",
         "Resource": "*"}))

    # certs/client.p12: binary.
    cert = sm.create_secret(Name="certs/client.p12", SecretBinary=bytes(range(32)))["ARN"]

    return {"functions": sorted(ids["functions"] + ["secrets-rotator"]), "rotator": rotator,
            "secrets": {"db": db, "api_key": api_key, "cert": cert}}


PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000") + bytes(64)


def seed_s3(session: boto3.Session) -> dict:
    s3 = session.client("s3")
    sqs = session.client("sqs")
    assets, logs, archive = "prod-assets-demo", "prod-logs-demo", "eu-archive-demo"

    s3.create_bucket(Bucket=logs)
    s3.create_bucket(Bucket=assets)
    s3.create_bucket(Bucket=archive, CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})

    # -- assets: every bucket feature turned on ------------------------------
    s3.put_bucket_versioning(Bucket=assets, VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_tagging(Bucket=assets, Tagging={"TagSet": [{"Key": "env", "Value": "prod"}, {"Key": "team", "Value": "web"}]})
    s3.put_bucket_encryption(Bucket=assets, ServerSideEncryptionConfiguration={
        "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}, "BucketKeyEnabled": True}]})
    s3.put_public_access_block(Bucket=assets, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": False, "RestrictPublicBuckets": False})
    s3.put_bucket_policy(Bucket=assets, Policy=json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Sid": "PublicRead", "Effect": "Allow", "Principal": "*", "Action": "s3:GetObject",
                       "Resource": f"arn:aws:s3:::{assets}/*"}]}))
    s3.put_bucket_cors(Bucket=assets, CORSConfiguration={"CORSRules": [
        {"ID": "web", "AllowedMethods": ["GET", "HEAD"], "AllowedOrigins": ["https://example.com"],
         "AllowedHeaders": ["*"], "ExposeHeaders": ["ETag"], "MaxAgeSeconds": 3600}]})
    s3.put_bucket_lifecycle_configuration(Bucket=assets, LifecycleConfiguration={"Rules": [
        {"ID": "expire-old-versions", "Status": "Enabled", "Filter": {"Prefix": ""},
         "NoncurrentVersionExpiration": {"NoncurrentDays": 30},
         "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}]})
    s3.put_bucket_website(Bucket=assets, WebsiteConfiguration={"IndexDocument": {"Suffix": "index.html"}})
    s3.put_bucket_acl(Bucket=logs, ACL="log-delivery-write")
    s3.put_bucket_logging(Bucket=assets, BucketLoggingStatus={"LoggingEnabled": {"TargetBucket": logs, "TargetPrefix": "access/"}})
    queue = sqs.create_queue(QueueName="asset-uploads")["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    s3.put_bucket_notification_configuration(Bucket=assets, NotificationConfiguration={"QueueConfigurations": [
        {"Id": "uploads", "QueueArn": queue_arn, "Events": ["s3:ObjectCreated:*"]}]})
    s3.put_bucket_versioning(Bucket=archive, VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_replication(Bucket=assets, ReplicationConfiguration={
        "Role": "arn:aws:iam::123456789012:role/s3-replication",
        "Rules": [{"ID": "to-archive", "Status": "Enabled", "Priority": 1, "Filter": {"Prefix": "images/"},
                   "DeleteMarkerReplication": {"Status": "Disabled"},
                   "Destination": {"Bucket": f"arn:aws:s3:::{archive}", "StorageClass": "GLACIER"}}]})

    def put(key, body, content_type="text/plain", **kw):
        s3.put_object(Bucket=assets, Key=key, Body=body, ContentType=content_type, **kw)

    put("index.html", "<!doctype html>\n<title>demo</title>\n<h1>Hello</h1>\n", "text/html", CacheControl="max-age=300")
    put("README.md", "# Assets\n\nStatic site assets.\n", "text/markdown")
    put("css/site.css", "body { font-family: sans-serif; }\n", "text/css")
    put("js/app.js", "export const greet = (name) => `hi ${name}`;\n", "application/javascript")
    put("config/app.json", json.dumps({"feature_flags": {"beta": False}}), "application/json")
    put("config/app.json", json.dumps({"feature_flags": {"beta": True}, "version": 2}, indent=2), "application/json",
        Metadata={"deployed-by": "ci", "commit": "4c1131c"}, Tagging="stage=live&owner=web")
    put("images/logo.png", PNG, "image/png")
    put("empty.txt", b"")
    put("logs/huge.log", ("".join(f"{i:07d} GET /index.html 200\n" for i in range(60_000))).encode())
    put("old/removed.txt", "gone soon")
    s3.delete_object(Bucket=assets, Key="old/removed.txt")  # leaves a delete marker
    upload = s3.create_multipart_upload(Bucket=assets, Key="videos/intro.mp4")["UploadId"]

    # -- logs: >1000 keys under one prefix exercises ListObjectsV2 pagination ----
    for i in range(1005):
        s3.put_object(Bucket=logs, Key=f"app/2024/12/{i:04d}.log", Body=b"ok\n")
    s3.put_object(Bucket=logs, Key="app/2024/11/0001.log", Body=b"ok\n")
    s3.put_bucket_lifecycle_configuration(Bucket=logs, LifecycleConfiguration={"Rules": [
        {"ID": "glacier-then-expire", "Status": "Enabled", "Filter": {"Prefix": "app/"},
         "Transitions": [{"Days": 30, "StorageClass": "GLACIER"}], "Expiration": {"Days": 365}}]})

    s3.put_object(Bucket=archive, Key="images/logo.png", Body=PNG)
    return {"buckets": [assets, logs, archive], "assets": assets, "logs": logs, "archive": archive, "upload": upload}


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(name, body)
    return buf.getvalue()


def seed_lambda(session: boto3.Session, ids: dict) -> dict:
    lam = session.client("lambda")
    logs = session.client("logs")
    sqs = session.client("sqs")
    s3 = session.client("s3")
    role = ids["lambda_role"]

    def queue(name):
        url = sqs.create_queue(QueueName=name)["QueueUrl"]
        return sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]

    orders_q, dlq = queue("orders"), queue("orders-failed")
    deps = [lam.publish_layer_version(LayerName="shared-deps", Description=f"requests + boto helpers v{v}",
                                      Content={"ZipFile": _zip({"python/helpers.py": f"VERSION = {v}\n"})},
                                      CompatibleRuntimes=["python3.12", "python3.13"], CompatibleArchitectures=["arm64"],
                                      LicenseInfo="MIT")["LayerVersionArn"] for v in (1, 2)]
    code = _zip({"app.py": "def handler(event, context):\n    return {'statusCode': 200}\n"})

    # orders-api: in the VPC, every Lambda feature turned on
    api = lam.create_function(
        FunctionName="orders-api", Runtime="python3.12", Role=role, Handler="app.handler", Code={"ZipFile": code},
        Description="Orders HTTP API", MemorySize=512, Timeout=15, Architectures=["arm64"], Layers=[deps[1]],
        Environment={"Variables": {"STAGE": "prod", "TABLE": "orders", "LOG_LEVEL": "info"}},
        VpcConfig={"SubnetIds": ids["subnets"], "SecurityGroupIds": [ids["app_sg"]]},
        TracingConfig={"Mode": "Active"}, KMSKeyArn=ids["data_key"], Tags={"team": "orders", "env": "prod"},
    )["FunctionArn"]
    lam.publish_version(FunctionName="orders-api", Description="initial release")
    lam.update_function_configuration(FunctionName="orders-api", Environment={"Variables": {
        "STAGE": "prod", "TABLE": "orders", "LOG_LEVEL": "warn"}})
    lam.publish_version(FunctionName="orders-api", Description="quieter logging")
    lam.create_alias(FunctionName="orders-api", Name="live", FunctionVersion="2", Description="production traffic",
                     RoutingConfig={"AdditionalVersionWeights": {"1": 0.1}})
    lam.create_alias(FunctionName="orders-api", Name="canary", FunctionVersion="2")
    lam.create_function_url_config(FunctionName="orders-api", AuthType="AWS_IAM")
    lam.put_function_concurrency(FunctionName="orders-api", ReservedConcurrentExecutions=50)
    lam.put_function_event_invoke_config(FunctionName="orders-api", MaximumRetryAttempts=1,
                                         DestinationConfig={"OnFailure": {"Destination": dlq}})
    lam.add_permission(FunctionName="orders-api", StatementId="apigw", Action="lambda:InvokeFunction",
                       Principal="apigateway.amazonaws.com")
    esm = lam.create_event_source_mapping(EventSourceArn=orders_q, FunctionName="orders-api", BatchSize=10)["UUID"]

    # thumbnailer: no VPC, triggered by S3
    thumb = lam.create_function(
        FunctionName="thumbnailer", Runtime="python3.13", Role=role, Handler="app.handler", Code={"ZipFile": code},
        Description="Resize uploaded images", MemorySize=1024, Timeout=60, Layers=[deps[0]],
    )["FunctionArn"]
    s3.put_bucket_notification_configuration(Bucket=ids["assets"], NotificationConfiguration={
        "QueueConfigurations": [{"Id": "uploads", "QueueArn": f"arn:aws:sqs:{REGION}:123456789012:asset-uploads",
                                 "Events": ["s3:ObjectCreated:*"]}],
        "LambdaFunctionConfigurations": [{"Id": "thumbs", "LambdaFunctionArn": thumb, "Events": ["s3:ObjectCreated:*"],
                                          "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "images/"}]}}}]})

    # nightly-report: never invoked, so it has no log group
    lam.create_function(FunctionName="nightly-report", Runtime="nodejs20.x", Role=role, Handler="index.handler",
                        Code={"ZipFile": _zip({"index.js": "exports.handler = async () => 'ok';\n"})})

    now = int(time.time() * 1000)
    streams = {
        "/aws/lambda/orders-api": {
            "2026/12/04/[2]8f14e45f": [f"START RequestId: r{i} Version: 2\n" if i % 3 == 0 else
                                       f"[INFO] order {1000 + i} accepted\n" if i % 3 == 1 else
                                       f"END RequestId: r{i - 2}\n" for i in range(30)],
            "2026/12/05/[2]c9f0f895": ["START RequestId: r100 Version: 2\n",
                                       "[ERROR] DynamoDB throttled: ProvisionedThroughputExceededException\n",
                                       "END RequestId: r100\n"],
        },
        "/aws/lambda/thumbnailer": {
            "2026/12/05/[$LATEST]45c48cce": [json.dumps({"level": "INFO", "msg": "resized", "key": f"images/{i}.png"})
                                             for i in range(5)],
        },
        "/ecs/web": {"web/nginx/1a2b": ['10.0.0.12 - - "GET /health" 200']},
    }
    for group, by_stream in streams.items():
        logs.create_log_group(logGroupName=group)
        for offset, (stream, lines) in enumerate(by_stream.items()):
            logs.create_log_stream(logGroupName=group, logStreamName=stream)
            base = now - (len(by_stream) - offset) * 3_600_000
            logs.put_log_events(logGroupName=group, logStreamName=stream,
                                logEvents=[{"timestamp": base + i * 1000, "message": m} for i, m in enumerate(lines)])
    logs.put_retention_policy(logGroupName="/aws/lambda/orders-api", retentionInDays=30)
    logs.tag_log_group(logGroupName="/aws/lambda/orders-api", tags={"team": "orders"})

    return {"functions": ["nightly-report", "orders-api", "thumbnailer"], "api": api, "thumb": thumb,
            "layers": deps, "esm": esm, "dlq": dlq}


def seed_dynamodb(session: boto3.Session, ids: dict) -> dict:
    ddb = session.client("dynamodb")
    lam = session.client("lambda")

    # orders: on-demand, composite key, a global and a local index, a stream with a
    # Lambda trigger, the orders KMS key, TTL, point-in-time recovery and a backup.
    orders = ddb.create_table(
        TableName="orders", BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": t} for n, t in
                              [("pk", "S"), ("sk", "S"), ("status", "S"), ("created", "S"), ("total", "N")]],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[{
            "IndexName": "by-status",
            "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}, {"AttributeName": "created", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["total"]}}],
        LocalSecondaryIndexes=[{
            "IndexName": "by-total",
            "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "total", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "KEYS_ONLY"}}],
        StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"},
        SSESpecification={"Enabled": True, "SSEType": "KMS", "KMSMasterKeyId": ids["data_key"]},
        DeletionProtectionEnabled=True,
        Tags=[{"Key": "team", "Value": "orders"}, {"Key": "env", "Value": "prod"}],
    )["TableDescription"]
    ddb.update_time_to_live(TableName="orders", TimeToLiveSpecification={"Enabled": True, "AttributeName": "expires_at"})
    ddb.update_continuous_backups(TableName="orders",
                                  PointInTimeRecoverySpecification={"PointInTimeRecoveryEnabled": True})
    statuses = ["PLACED", "PAID", "SHIPPED", "DELIVERED"]
    for i in range(12):
        customer = f"customer#{100 + i % 4}"
        ddb.put_item(TableName="orders", Item={
            "pk": {"S": customer}, "sk": {"S": f"order#{1000 + i}"},
            "status": {"S": statuses[i % 4]}, "created": {"S": f"2026-12-{1 + i:02d}T10:00:00Z"},
            "total": {"N": f"{19.5 + i * 7.25:.2f}"}, "gift": {"BOOL": i % 5 == 0},
            "lines": {"L": [{"M": {"sku": {"S": f"SKU-{i}"}, "qty": {"N": str(1 + i % 3)}}}]},
            "tags": {"SS": ["web", "priority"] if i % 3 == 0 else ["web"]},
            "coupon": {"NULL": True} if i % 2 else {"S": "WINTER10"},
        })
    ddb.put_item(TableName="orders", Item={"pk": {"S": "customer#100"}, "sk": {"S": "profile"},
                                           "name": {"S": "Ada"}, "avatar": {"B": b"\x89PNG"}})
    backup = ddb.create_backup(TableName="orders", BackupName="orders-pre-migration")["BackupDetails"]["BackupArn"]

    # The stream feeds the nightly report.
    stream_esm = lam.create_event_source_mapping(EventSourceArn=orders["LatestStreamArn"], FunctionName="nightly-report",
                                                 StartingPosition="LATEST", BatchSize=100)["UUID"]

    # sessions: provisioned, hash key only, default encryption, TTL, no stream.
    ddb.create_table(
        TableName="sessions", BillingMode="PROVISIONED",
        ProvisionedThroughput={"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
        AttributeDefinitions=[{"AttributeName": "session_id", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "session_id", "KeyType": "HASH"}],
    )
    ddb.update_time_to_live(TableName="sessions", TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"})
    for i in range(3):
        ddb.put_item(TableName="sessions", Item={"session_id": {"S": f"s-{i:04x}"}, "user": {"S": f"user{i}"},
                                                 "ttl": {"N": str(1_800_000_000 + i)}})

    return {"orders_table": orders["TableArn"], "orders_stream": orders["LatestStreamArn"],
            "orders_backup": backup, "stream_esm": stream_esm}


def _moto_elasticache_shim() -> None:
    """moto 5.2 keeps a cache cluster's security groups and node count but never
    reports SecurityGroups, CacheNodes or a Memcached ConfigurationEndpoint. It
    also only records the replication group and node count for engine "redis",
    so Valkey nodes are created as Redis OSS and relabelled."""
    from moto.elasticache.models import CacheCluster

    if hasattr(CacheCluster, "cache_nodes"):
        return
    init = CacheCluster.__init__

    def __init__(self, *args, engine=None, **kwargs):
        init(self, *args, engine="redis" if engine == "valkey" else engine, **kwargs)
        self.engine = engine or self.engine

    CacheCluster.__init__ = __init__

    def address(c, node=None):
        return f"{c.cache_cluster_id}{'.' + node if node else '.cfg'}.abc123.use1.cache.amazonaws.com"

    CacheCluster.security_groups = property(
        lambda c: [{"SecurityGroupId": g, "Status": "active"} for g in c.security_group_ids])
    CacheCluster.cache_nodes = property(lambda c: [
        {"CacheNodeId": f"{i:04d}", "CacheNodeStatus": "available", "ParameterGroupStatus": "in-sync",
         "CustomerAvailabilityZone": c.preferred_availability_zone or f"{REGION}a",
         "Endpoint": {"Address": address(c, f"{i:04d}"), "Port": c.port}}
        for i in range(1, c.num_cache_nodes + 1)])
    CacheCluster.configuration_endpoint = property(
        lambda c: {"Address": address(c), "Port": c.port} if c.engine == "memcached" else None)


def seed_elasticache(session: boto3.Session, ids: dict) -> dict:
    """`sessions`: a Redis OSS replication group (primary + replica, Multi-AZ, the
    orders KMS key, slow log to CloudWatch, a manual snapshot). `leaderboard`: a
    Valkey group in cluster mode with two shards. `catalog`: a 3-node Memcached
    cluster. All in one subnet group behind the app security group."""
    _moto_elasticache_shim()
    ec = session.client("elasticache")
    session.client("logs").create_log_group(logGroupName="/elasticache/sessions/slow-log")
    subnet_group = ec.create_cache_subnet_group(
        CacheSubnetGroupName="prod-cache", CacheSubnetGroupDescription="Private cache subnets",
        SubnetIds=ids["subnets"], Tags=[{"Key": "env", "Value": "prod"}])["CacheSubnetGroup"]["ARN"]
    placement = {"CacheSubnetGroupName": "prod-cache", "SecurityGroupIds": [ids["app_sg"]]}

    sessions = ec.create_replication_group(
        ReplicationGroupId="sessions", ReplicationGroupDescription="Web session store",
        Engine="redis", EngineVersion="7.1", CacheNodeType="cache.r7g.large", ReplicasPerNodeGroup=1,
        AutomaticFailoverEnabled=True, MultiAZEnabled=True, SnapshotRetentionLimit=7,
        AtRestEncryptionEnabled=True, KmsKeyId=ids["data_key"], TransitEncryptionEnabled=True,
        LogDeliveryConfigurations=[{
            "LogType": "slow-log", "DestinationType": "cloudwatch-logs", "LogFormat": "json",
            "DestinationDetails": {"CloudWatchLogsDetails": {"LogGroup": "/elasticache/sessions/slow-log"}}}],
        Tags=[{"Key": "team", "Value": "web"}, {"Key": "env", "Value": "prod"}], **placement,
    )["ReplicationGroup"]["ARN"]
    leaderboard = ec.create_replication_group(
        ReplicationGroupId="leaderboard", ReplicationGroupDescription="Game leaderboard",
        Engine="valkey", EngineVersion="8.0", CacheNodeType="cache.m7g.large", ClusterMode="enabled",
        NumNodeGroups=2, ReplicasPerNodeGroup=1, AutomaticFailoverEnabled=True, **placement,
    )["ReplicationGroup"]
    # moto doesn't create a replication group's member clusters.
    members = [("sessions", "redis", "7.1", "cache.r7g.large", m) for m in ["sessions-001", "sessions-002"]]
    members += [("leaderboard", "valkey", "8.0", "cache.m7g.large", m) for m in leaderboard["MemberClusters"]]
    for i, (group, engine, version, node_type, cluster_id) in enumerate(members):
        ec.create_cache_cluster(CacheClusterId=cluster_id, ReplicationGroupId=group, Engine=engine,
                                EngineVersion=version, CacheNodeType=node_type,
                                PreferredAvailabilityZone=f"{REGION}{'ab'[i % 2]}", **placement)

    catalog = ec.create_cache_cluster(
        CacheClusterId="catalog", Engine="memcached", EngineVersion="1.6.22", CacheNodeType="cache.t4g.small",
        NumCacheNodes=3, Port=11211, PreferredAvailabilityZone=f"{REGION}a",
        Tags=[{"Key": "team", "Value": "catalog"}], **placement)["CacheCluster"]["ARN"]

    snapshot = ec.create_snapshot(SnapshotName="sessions-before-upgrade", ReplicationGroupId="sessions",
                                  Tags=[{"Key": "reason", "Value": "upgrade"}])["Snapshot"]["ARN"]
    user = ec.create_user(UserId="orders-app", UserName="orders-app", Engine="redis",
                          AccessString="on ~orders:* +@read +@write", NoPasswordRequired=False,
                          AuthenticationMode={"Type": "password", "Passwords": ["correct-horse-battery-staple"]})["ARN"]
    return {"cache_rg": sessions, "cache_cluster": catalog, "cache_subnet_group": subnet_group,
            "cache_snapshot": snapshot, "cache_user": user}


def _moto_eni_dns_shim() -> None:
    """moto 5.2's RunTask reads `private_dns_name` off ENIs, which it never defines."""
    from moto.ec2.models.elastic_network_interfaces import NetworkInterface

    if not hasattr(NetworkInterface, "private_dns_name"):
        NetworkInterface.private_dns_name = property(
            lambda eni: f"ip-{eni.private_ip_address.replace('.', '-')}.ec2.internal")


def seed_ecs(session: boto3.Session, ids: dict) -> dict:
    """Two clusters: `prod` (a Fargate web service behind the ALB's target group,
    an EC2-backed worker service on a container instance, a one-off task) and an
    empty `staging`. Task definitions: web (2 revisions), web-worker (prefix trap)."""
    ecs = session.client("ecs")
    ec2 = session.client("ec2")
    iam = session.client("iam")
    task_role = iam.create_role(RoleName="web-task", AssumeRolePolicyDocument=_trust("ecs-tasks.amazonaws.com"),
                                Description="Runs the web containers")["Role"]["Arn"]
    exec_role = iam.create_role(RoleName="ecs-task-execution", AssumeRolePolicyDocument=_trust("ecs-tasks.amazonaws.com"))["Role"]["Arn"]
    iam.attach_role_policy(RoleName="ecs-task-execution",
                           PolicyArn=AWS_POLICY + "service-role/AmazonECSTaskExecutionRolePolicy")

    prod = ecs.create_cluster(clusterName="prod", tags=[{"key": "env", "value": "prod"}],
                              settings=[{"name": "containerInsights", "value": "enabled"}])["cluster"]["clusterArn"]
    ecs.create_cluster(clusterName="staging")

    def web_def(image: str):
        return ecs.register_task_definition(
            family="web", taskRoleArn=task_role, executionRoleArn=exec_role, networkMode="awsvpc",
            requiresCompatibilities=["FARGATE"], cpu="256", memory="512", tags=[{"key": "team", "value": "web"}],
            containerDefinitions=[{
                "name": "nginx", "image": image, "essential": True, "memory": 384,
                "portMappings": [{"containerPort": 80, "protocol": "tcp"}],
                "environment": [{"name": "STAGE", "value": "prod"}, {"name": "UPSTREAM", "value": "orders-api"}],
                "logConfiguration": {"logDriver": "awslogs", "options": {
                    "awslogs-group": "/ecs/web", "awslogs-region": REGION, "awslogs-stream-prefix": "web"}},
            }, {"name": "xray", "image": "amazon/aws-xray-daemon:3.3", "essential": False, "memoryReservation": 64}],
        )["taskDefinition"]["taskDefinitionArn"]

    web_defs = [web_def("nginx:1.25"), web_def("nginx:1.27")]
    worker_def = ecs.register_task_definition(
        family="web-worker", containerDefinitions=[{"name": "worker", "image": "orders-worker:42", "memory": 256,
                                                    "essential": True}],
    )["taskDefinition"]["taskDefinitionArn"]

    web = ecs.create_service(
        cluster="prod", serviceName="web", taskDefinition=web_defs[1], desiredCount=2, launchType="FARGATE",
        loadBalancers=[{"targetGroupArn": ids["tg"], "containerName": "nginx", "containerPort": 80}],
        networkConfiguration={"awsvpcConfiguration": {"subnets": ids["subnets"], "securityGroups": [ids["app_sg"]]}},
        tags=[{"key": "team", "value": "web"}],
    )["service"]["serviceArn"]

    # An EC2 container instance for the worker service.
    doc = json.dumps({"instanceId": ids["instances"][0], "region": REGION})
    ci = ecs.register_container_instance(cluster="prod", instanceIdentityDocument=doc)["containerInstance"]
    worker = ecs.create_service(cluster="prod", serviceName="worker", taskDefinition=worker_def,
                                desiredCount=1)["service"]["serviceArn"]
    ecs.start_task(cluster="prod", taskDefinition=worker_def, containerInstances=[ci["containerInstanceArn"]],
                   group="service:worker", startedBy="ecs-svc")
    _moto_eni_dns_shim()
    ecs.run_task(cluster="prod", taskDefinition=web_defs[1], count=2, launchType="FARGATE", group="service:web",
                 networkConfiguration={"awsvpcConfiguration": {"subnets": ids["subnets"], "securityGroups": [ids["app_sg"]]}})
    oneoff = ecs.run_task(cluster="prod", taskDefinition=worker_def, count=1, launchType="EC2",
                          group="family:web-worker")["tasks"][0]["taskArn"]
    return {"cluster": prod, "web_svc": web, "worker_svc": worker, "web_defs": web_defs, "worker_def": worker_def,
            "container_instance": ci["containerInstanceArn"], "oneoff_task": oneoff, "task_role": task_role}



def _moto_cloudfront_shim() -> None:
    """moto 5.2 drops a behavior's function and Lambda@Edge associations, and
    reports CloudFrontDefaultCertificate even when an ACM certificate is set."""
    from moto.cloudfront.models import DefaultCacheBehaviour, ViewerCertificate

    if getattr(DefaultCacheBehaviour, "_awsnav_shim", False):
        return
    behaviour_init, cert_init = DefaultCacheBehaviour.__init__, ViewerCertificate.__init__

    def init_behaviour(self, config):
        behaviour_init(self, config)
        for key, attr in [("FunctionAssociations", "function_associations"),
                          ("LambdaFunctionAssociations", "lambda_function_associations")]:
            if items := (config.get(key) or {}).get("Items"):
                setattr(self, attr, {"Quantity": len(items), "Items": items})

    def init_cert(self, config):
        cert_init(self, config)
        if config.get("ACMCertificateArn") or config.get("IAMCertificateId"):
            self.cloud_front_default_certificate = False

    DefaultCacheBehaviour.__init__ = init_behaviour
    ViewerCertificate.__init__ = init_cert
    DefaultCacheBehaviour._awsnav_shim = True


# AWS-managed cache policies (moto doesn't implement policies; the IDs are fixed).
CACHING_OPTIMIZED = "658327ea-f89d-4fab-a63d-7e88639e58f6"
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"


def seed_cloudfront(session: boto3.Session, ids: dict) -> dict:
    """`web` (www.example.com on the imported ACM certificate): the ALB for
    dynamic requests behind a viewer-request function, /static/* from the
    assets bucket through an origin access control, logs to the logs bucket,
    two invalidations. `archive`: a disabled distribution on the default
    certificate in front of the archive bucket's website endpoint."""
    _moto_cloudfront_shim()
    cf = session.client("cloudfront")
    lb_dns = session.client("elbv2").describe_load_balancers(LoadBalancerArns=[ids["lb"]])["LoadBalancers"][0]["DNSName"]
    oac = cf.create_origin_access_control(OriginAccessControlConfig={
        "Name": "assets-oac", "Description": "Signed requests to the assets bucket", "SigningProtocol": "sigv4",
        "SigningBehavior": "always", "OriginAccessControlOriginType": "s3"})["OriginAccessControl"]["Id"]
    code = (b"function handler(event) {\n"
            b"    var request = event.request;\n"
            b"    if (request.uri.endsWith('/')) {\n"
            b"        request.uri += 'index.html';\n"
            b"    }\n"
            b"    return request;\n"
            b"}\n")
    fn = cf.create_function(Name="index-rewrite", FunctionConfig={"Comment": "Append index.html to directory URIs",
                                                                   "Runtime": "cloudfront-js-2.0"},
                            FunctionCode=code)["FunctionSummary"]["FunctionMetadata"]["FunctionARN"]

    def origins(*items):
        return {"Quantity": len(items), "Items": list(items)}

    web = cf.create_distribution_with_tags(DistributionConfigWithTags={"DistributionConfig": {
        "CallerReference": "web", "Comment": "Public site", "Enabled": True, "PriceClass": "PriceClass_100",
        "Aliases": {"Quantity": 1, "Items": ["www.example.com"]},
        "Origins": origins(
            {"Id": "app", "DomainName": lb_dns,
             "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only"}},
            {"Id": "assets", "DomainName": f"{ids['assets']}.s3.{REGION}.amazonaws.com",
             "S3OriginConfig": {"OriginAccessIdentity": ""}, "OriginAccessControlId": oac}),
        "DefaultCacheBehavior": {
            "TargetOriginId": "app", "ViewerProtocolPolicy": "redirect-to-https", "CachePolicyId": CACHING_DISABLED,
            "FunctionAssociations": {"Quantity": 1, "Items": [{"FunctionARN": fn, "EventType": "viewer-request"}]}},
        "CacheBehaviors": {"Quantity": 1, "Items": [{
            "PathPattern": "/static/*", "TargetOriginId": "assets", "ViewerProtocolPolicy": "https-only",
            "CachePolicyId": CACHING_OPTIMIZED}]},
        "ViewerCertificate": {"ACMCertificateArn": ids["cert_imported"], "SSLSupportMethod": "sni-only",
                              "MinimumProtocolVersion": "TLSv1.2_2021"},
        "Logging": {"Enabled": True, "IncludeCookies": False, "Bucket": f"{ids['logs']}.s3.amazonaws.com",
                    "Prefix": "cloudfront/"},
    }, "Tags": {"Items": [{"Key": "env", "Value": "prod"}, {"Key": "team", "Value": "web"}]}})["Distribution"]
    for ref, paths in [("deploy-41", ["/*"]), ("deploy-42", ["/index.html", "/static/app.js"])]:
        cf.create_invalidation(DistributionId=web["Id"], InvalidationBatch={
            "Paths": {"Quantity": len(paths), "Items": paths}, "CallerReference": ref})

    archive = cf.create_distribution(DistributionConfig={
        "CallerReference": "archive", "Comment": "Old site (retired)", "Enabled": False,
        "Origins": origins({"Id": "archive-site", "DomainName": f"{ids['archive']}.s3-website-{REGION}.amazonaws.com",
                            "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443,
                                                   "OriginProtocolPolicy": "http-only"}}),
        "DefaultCacheBehavior": {"TargetOriginId": "archive-site", "ViewerProtocolPolicy": "allow-all",
                                 "CachePolicyId": CACHING_OPTIMIZED},
    })["Distribution"]
    return {"cf_web": web["Id"], "cf_web_arn": web["ARN"], "cf_web_domain": web["DomainName"],
            "cf_archive": archive["Id"], "cf_oac": oac, "cf_function": fn}


@contextmanager
def demo_session():
    """Yield a boto3 Session backed by a freshly seeded moto environment."""
    from moto import mock_aws  # optional dependency: `uv sync --extra demo`

    os.environ.pop("AWS_PROFILE", None)
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        os.environ[k] = v
    # AWS-managed policies (ReadOnlyAccess, ...) so attachments resolve like they do for real.
    # No Docker: invoking a Lambda (Secrets Manager rotation does) returns a stub.
    with mock_aws(config={"iam": {"load_aws_managed_policies": True}, "lambda": {"use_docker": False}}):
        session = boto3.Session(region_name=REGION)
        ids = seed(session)
        yield session, ids
