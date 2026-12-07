"""End-to-end graph traversal through real boto3 against moto."""

from awsnav.engine import Target


def rel(engine, qname, name):
    return next(r for r in engine.registry.get(qname).relations if r.name == name)


def only(engine, qname, item_id):
    rt = engine.registry.get(qname)
    items = [i for i in engine.fetch(Target(rt)) if rt.item_id(i) == item_id]
    assert len(items) == 1
    return items[0]


def ids_of(engine, target, items):
    return sorted(target.rtype.item_id(i) for i in items)


def test_vpc_children_and_client_side_join(env):
    engine, ids = env
    vpc = only(engine, "ec2.Vpc", ids["vpc"])
    assert engine.registry.get("ec2.Vpc").row(vpc)[1] == "prod"  # tag() column

    t = engine.follow(rel(engine, "ec2.Vpc", "Subnets"), vpc)
    assert ids_of(engine, t, engine.fetch(t)) == sorted(ids["subnets"])

    t = engine.follow(rel(engine, "ec2.Vpc", "Load Balancers"), vpc)  # match: {VpcId: ...}
    assert ids_of(engine, t, engine.fetch(t)) == [ids["lb"]]


def test_reverse_reference_security_group_to_instances(env):
    engine, ids = env
    sg = only(engine, "ec2.SecurityGroup", ids["app_sg"])
    t = engine.follow(rel(engine, "ec2.SecurityGroup", "Instances"), sg)
    assert ids_of(engine, t, engine.fetch(t)) == sorted(ids["instances"])

    web = only(engine, "ec2.SecurityGroup", ids["web_sg"])
    t = engine.follow(rel(engine, "ec2.SecurityGroup", "Load Balancers"), web)  # match on a list field
    assert ids_of(engine, t, engine.fetch(t)) == [ids["lb"]]


def test_lb_to_instance_across_services(env):
    engine, ids = env
    lb = only(engine, "elbv2.LoadBalancer", ids["lb"])
    listeners = engine.fetch(engine.follow(rel(engine, "elbv2.LoadBalancer", "Listeners"), lb))
    by_label = {engine.registry.get("elbv2.Listener").item_label(l): l for l in listeners}
    assert set(by_label) == {"HTTP:80", "HTTPS:443"}
    listener = by_label["HTTP:80"]

    (tg,) = engine.fetch(engine.follow(rel(engine, "elbv2.Listener", "Target Groups"), listener))
    targets = engine.fetch(engine.follow(rel(engine, "elbv2.TargetGroup", "Targets"), tg))
    assert len(targets) == 2

    t = engine.follow(rel(engine, "elbv2.TargetHealth", "Instance"), targets[0])
    (inst,) = engine.fetch(t)
    assert inst["InstanceId"] in ids["instances"]


def test_unresolvable_relation_is_unavailable(env):
    engine, ids = env
    sg = only(engine, "ec2.SecurityGroup", ids["web_sg"])
    rules = engine.fetch(engine.follow(rel(engine, "ec2.SecurityGroup", "Rules"), sg))
    cidr_rule = next(r for r in rules if r.get("CidrIpv4") == "0.0.0.0/0")
    # No referenced group => the relation must not run an unfiltered DescribeSecurityGroups.
    assert not rel(engine, "ec2.SecurityGroupRule", "Referenced Group").available(cidr_rule, cidr_rule["SecurityGroupRuleId"])


def test_tags_inline_and_via_api(env):
    engine, ids = env
    inst = only(engine, "ec2.Instance", ids["instances"][0])
    assert ("role", "app") in engine.tags(engine.registry.get("ec2.Instance"), inst)

    lb = only(engine, "elbv2.LoadBalancer", ids["lb"])
    assert engine.tags(engine.registry.get("elbv2.LoadBalancer"), lb) == [("env", "prod")]


def test_document_user_data_base64(env):
    engine, ids = env
    rt = engine.registry.get("ec2.Instance")
    inst = only(engine, "ec2.Instance", ids["instances"][0])
    text = engine.document(rt, rt.documents[0], inst).text
    assert "nginx" in text


def test_lookup_by_id_and_arn(env):
    engine, ids = env
    for value, qname in [(ids["app_sg"], "ec2.SecurityGroup"), (ids["lb"], "elbv2.LoadBalancer"), (ids["tg"], "elbv2.TargetGroup")]:
        t = engine.lookup(value)
        assert t.rtype.qname == qname
        assert ids_of(engine, t, engine.fetch(t)) == [value]
    assert engine.lookup("not-an-id") is None
