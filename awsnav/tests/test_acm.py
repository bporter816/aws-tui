"""ACM through the generic engine: the home list (every key type), the details
panel, PEM documents, and the links between certificates and ELB listeners."""

import pytest

from awsnav.engine import Target


@pytest.fixture
def h(env):
    engine, ids = env

    class H:
        e = engine

        @staticmethod
        def get(qname):
            return engine.registry.get(qname)

        @staticmethod
        def items(qname, params=None):
            return engine.fetch(Target(H.get(qname), params or {}))

        @staticmethod
        def cert(arn):
            return next(c for c in H.items("acm.Certificate") if c["CertificateArn"] == arn)

        @staticmethod
        def follow(qname, name, item):
            target = engine.follow(H.get(qname).relation(name), item)
            return target, engine.fetch(target)

        @staticmethod
        def doc(qname, item, name):
            rt = H.get(qname)
            return engine.document(rt, next(d for d in rt.documents if d.name == name), item)

        @staticmethod
        def panel(qname, item):
            rt = H.get(qname)
            return {v.label: v.value for v in engine.panel(rt, rt.panels[0], item)}

    H.ids = ids
    return H


def test_roots(h):
    roots = dict(h.e.roots())
    assert [rt.title for rt in roots["ACM"]] == ["Certificates"]


def test_home_list(h):
    rt = h.get("acm.Certificate")
    assert rt.enter == "Details"
    rows = {rt.item_label(c): rt.row(c) for c in h.items("acm.Certificate")}
    assert set(rows) == {"api.example.com", "www.example.com"}
    assert rows["api.example.com"][1:3] == ["Pending Validation", "Amazon Issued"]
    assert rows["www.example.com"][1:3] == ["Issued", "Imported"]


def test_imported_certificate(h):
    rt = h.get("acm.Certificate")
    cert = h.cert(h.ids["cert_imported"])
    props = h.panel("acm.Certificate", cert)
    assert props["Issuer"] == "Demo Root CA" and props["Subject"] == "CN=www.example.com"
    assert props["Key Algorithm"] == "RSA_2048"

    assert h.doc("acm.Certificate", cert, "Certificate").text.startswith("-----BEGIN CERTIFICATE-----")
    assert h.doc("acm.Certificate", cert, "Chain").text.startswith("-----BEGIN CERTIFICATE-----")
    validation = next(d for d in rt.documents if d.name == "Validation")
    assert not validation.available(cert, cert["CertificateArn"])  # only for ACM-issued certs
    assert ("env", "prod") in h.e.tags(rt, cert)


def test_pending_certificate(h):
    rt = h.get("acm.Certificate")
    cert = h.cert(h.ids["cert_requested"])
    assert "*.api.example.com" in h.doc("acm.Certificate", cert, "Validation").text
    assert ("team", "orders") in h.e.tags(rt, cert)


def test_listener_to_certificate_and_back(h):
    listeners = h.items("elbv2.Listener", {"LoadBalancerArn": h.ids["lb"]})
    by_port = {l["Port"]: l for l in listeners}
    http_rel = h.get("elbv2.Listener").relation("Certificate")
    assert not http_rel.available(by_port[80], by_port[80]["ListenerArn"])

    _, (cert,) = h.follow("elbv2.Listener", "Certificate", by_port[443])
    assert cert["CertificateArn"] == h.ids["cert_imported"]
    assert h.get("acm.CertificateDetail").item_label(cert) == "www.example.com"

    _, back = h.follow("acm.CertificateDetail", "Listeners", cert)
    assert [l["ListenerArn"] for l in back] == [h.ids["https_listener"]]


def test_load_balancers_relation_reads_in_use_by(h):
    # Real ACM reports load balancer ARNs in InUseBy (moto reports listeners).
    rel = h.get("acm.CertificateDetail").relation("Load Balancers")
    cert = {"CertificateArn": "arn:x", "InUseBy": [h.ids["lb"], "arn:aws:cloudfront::123456789012:distribution/E1"]}
    target = h.e.follow(rel, cert)
    assert target.params == {"LoadBalancerArns": [h.ids["lb"]]}
    assert [lb["LoadBalancerName"] for lb in h.e.fetch(target)] == ["prod-web"]
    assert not rel.available({"InUseBy": []}, "arn:x")


def test_lookup(h):
    target = h.e.lookup(h.ids["cert_imported"])
    assert target.rtype.qname == "acm.CertificateDetail"
    assert [target.rtype.item_label(c) for c in h.e.fetch(target)] == ["www.example.com"]
