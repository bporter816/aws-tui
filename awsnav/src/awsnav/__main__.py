from __future__ import annotations

import argparse
import sys
from contextlib import nullcontext

import boto3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="awsnav", description="Spec-driven AWS resource browser")
    parser.add_argument("--profile")
    parser.add_argument("--region")
    parser.add_argument("--demo", action="store_true", help="browse a seeded in-process fake AWS (needs the 'demo' extra)")
    parser.add_argument("--check", action="store_true", help="validate specs against the AWS API models and exit")
    args = parser.parse_args(argv)

    from .spec import Registry

    registry = Registry.load()

    if args.check:
        from .checker import check

        errors = check(registry)
        for e in errors:
            print(e)
        print(f"{len(registry.types)} resource types, {len(errors)} errors")
        return 1 if errors else 0

    from .app import AwsNav
    from .engine import Engine
    from .invoker import Invoker

    if args.demo:
        from .demo import demo_session

        ctx = demo_session()
    else:
        ctx = nullcontext((boto3.Session(profile_name=args.profile, region_name=args.region), None))

    with ctx as (session, _):
        invoker = Invoker(session)
        label = "demo" if args.demo else f"{invoker.profile}@{invoker.region}"
        AwsNav(Engine(registry, invoker), label).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
