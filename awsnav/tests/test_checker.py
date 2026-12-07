from pathlib import Path

import pytest
import yaml

from awsnav.checker import check
from awsnav.spec import Registry, SpecError

SPECS = Path(__file__).parent.parent / "src" / "awsnav" / "specs"


def test_shipped_specs_are_valid():
    assert check() == []


def _mutated(tmp_path, service, mutate):
    for p in SPECS.glob("*.yaml"):
        doc = yaml.safe_load(p.read_text())
        if doc["service"] == service:
            mutate(doc["resources"])
        (tmp_path / p.name).write_text(yaml.safe_dump(doc))
    return Registry.load(tmp_path)


@pytest.mark.parametrize(
    "service,mutate,needle",
    [
        # unknown operation
        ("ec2", lambda r: r["Vpc"]["list"].update(op="DescribeVpcz"), "no operation 'DescribeVpcz'"),
        # typo in a column path
        ("ec2", lambda r: r["Vpc"]["columns"].update(CIDR="CidrBlok"), "no field 'CidrBlok'"),
        # field applied to a list without projection
        ("ec2", lambda r: r["Instance"]["columns"].update(SG="SecurityGroups.GroupId"), "use [].GroupId"),
        # wrong parameter name on the target op
        ("elbv2", lambda r: r["LoadBalancer"]["relations"]["Listeners"]["params"].update(LoadBalancerArns="$.LoadBalancerArn"),
         "no member 'LoadBalancerArns'"),
        # scalar fed to a list parameter
        ("ec2", lambda r: r["Subnet"]["relations"]["VPC"]["params"].update(VpcIds="$.VpcId"), "wants a list"),
        # bad nested member inside EC2 Filters
        ("ec2", lambda r: r["Vpc"]["relations"]["Subnets"]["params"]["Filters"][0].update(Valuez=["$.VpcId"]),
         "no member 'Valuez'"),
        # missing required input (DescribeTargetHealth needs TargetGroupArn)
        ("elbv2", lambda r: r["TargetGroup"]["relations"]["Targets"].update(params={"Targets": [{"Id": "$.VpcId"}]}),
         "requires ['TargetGroupArn']"),
        # client-side join on a field the target doesn't have
        ("ec2", lambda r: r["Vpc"]["relations"]["Load Balancers"].update(match={"Vpc": "$.VpcId"}), "no field 'Vpc'"),
        # unknown JMESPath function
        ("ec2", lambda r: r["Vpc"]["columns"].update(State="titel(State)"), "unknown function 'titel'"),
        # documents: bad output path
        ("ec2", lambda r: r["Instance"]["documents"]["User Data"].update(path="UserData.Valu"), "no field 'Valu'"),
        # merge() in a list expression yields a typed record, not "unknown"
        ("kms", lambda r: r["KeyDetail"]["columns"].update(State="KeyStat"), "no field 'KeyStat'"),
    ],
)
def test_checker_catches(tmp_path, service, mutate, needle):
    errs = check(_mutated(tmp_path, service, mutate))
    assert any(needle in e for e in errs), errs


def test_loader_rejects_key_clash(tmp_path):
    def clash(r):
        r["Vpc"]["relations"]["Instances"]["key"] = "s"

    with pytest.raises(SpecError, match="key 's'"):
        _mutated(tmp_path, "ec2", clash)


def test_loader_rejects_unknown_target(tmp_path):
    with pytest.raises(SpecError, match="unknown type 'ec2.Nope'"):
        _mutated(tmp_path, "ec2", lambda r: r["Vpc"]["relations"].update(X={"to": "Nope", "params": {"A": 1}}))


@pytest.mark.parametrize(
    "mutate,needle",
    [
        # a field neither union member (CommonPrefix | Object) has
        (lambda r: r["Object"]["columns"].update(Size="Sise"), "no field 'Sise'"),
        # but a field only one member has is fine (checked by test_shipped_specs_are_valid)
        # $ctx is checked against the *listing's* input (ListObjectsV2Request)
        (lambda r: r["Object"]["documents"]["Contents"]["params"].update(Bucket="$ctx.Buckett"), "no field 'Buckett'"),
        # lookup $ctx only has the regex's named groups
        (lambda r: r["Object"]["lookup"]["params"].update(Bucket="$ctx.bucke"), "no field 'bucke' on record"),
        # synthetic records from multi-select hashes are checked too
        (lambda r: r["Notification"]["columns"].update(Target="Targett"), "no field 'Targett' on record"),
        # range needs the operation to accept Range
        (lambda r: r["Object"]["documents"]["Contents"].update(op="GetObjectTagging", path="TagSet"), "no 'Range' parameter"),
        # panel rows: path checked against each row's own operation output
        (lambda r: r["Bucket"]["panels"]["Properties"]["rows"]["Versioning"].update(path="Statuz"), "no field 'Statuz'"),
        # panel-level op default applies, and required inputs are enforced
        (lambda r: r["Object"]["panels"]["Metadata"]["params"].pop("Key"), "requires ['Key']"),
        # optional keys still have to exist on the input
        (lambda r: r["Object"]["relations"]["Open"]["params"].update({"Prefixx?": "$.Prefix"}), "no member 'Prefixx'"),
    ],
)
def test_checker_catches_s3(tmp_path, mutate, needle):
    errs = check(_mutated(tmp_path, "s3", mutate))
    assert any(needle in e for e in errs), errs


def test_loader_rejects_unknown_enter(tmp_path):
    with pytest.raises(SpecError, match="enter names unknown relation/document/panel 'Nope'"):
        _mutated(tmp_path, "s3", lambda r: r["Bucket"].update(enter="Nope"))


def test_checker_catches_computed_match_key(tmp_path):
    def mutate(r):
        r["LogGroup"]["relations"]["Function"]["match"] = {"LoggingConfig.LogGroupp || FunctionName": "$.logGroupName"}

    errs = check(_mutated(tmp_path, "logs", mutate))
    assert any("no field 'LogGroupp'" in e for e in errs), errs


def test_checker_catches_template_expression(tmp_path):
    def mutate(r):
        r["Function"]["relations"]["Log Streams"]["params"]["logGroupName"] = "$.LoggingConfig.LogGroup || join('', ['/aws/lambda/', FunctionNam])"

    errs = check(_mutated(tmp_path, "lambda", mutate))
    assert any("no field 'FunctionNam'" in e for e in errs), errs


def test_enter_may_name_a_document(tmp_path):
    with pytest.raises(SpecError, match="enter names unknown"):
        _mutated(tmp_path, "logs", lambda r: r["LogStream"].update(enter="Logz"))


@pytest.mark.parametrize(
    "mutate,needle",
    [
        # columns are checked against the describe step's items, not the bare ARNs
        (lambda r: r["Service"]["columns"].update(Name="serviceNam"), "no field 'serviceNam' on Service"),
        # ids must name a parameter of the describe call...
        (lambda r: r["Service"]["list"]["describe"].update(ids="servicez"), "has no 'servicez' parameter"),
        # ...that takes a list
        (lambda r: r["Service"]["list"]["describe"].update(ids="cluster"), "DescribeServices.cluster isn't a list"),
        # describe params read $ctx, typed as the list call's input (ListServicesRequest)
        (lambda r: r["Service"]["list"]["describe"]["params"].update({"cluster?": "$ctx.clustr"}), "no field 'clustr'"),
        # required inputs of the describe call, other than ids, must be supplied
        (lambda r: r["Task"]["list"]["describe"].update(op="DescribeTaskSets", ids="taskSets", items="taskSets"), "requires ['cluster', 'service']"),
        # a path of three or more fields is checked all the way down
        (lambda r: r["Service"]["relations"]["Subnets"]["params"].update(SubnetIds="$.networkConfiguration.awsvpcConfiguration.subnetz"),
         "no field 'subnetz'"),
    ],
)
def test_checker_catches_ecs(tmp_path, mutate, needle):
    errs = check(_mutated(tmp_path, "ecs", mutate))
    assert any(needle in e for e in errs), errs


def test_loader_rejects_bad_batch(tmp_path):
    with pytest.raises(SpecError, match="batch must be a positive integer"):
        _mutated(tmp_path, "ecs", lambda r: r["Service"]["list"]["describe"].update(batch=0))
