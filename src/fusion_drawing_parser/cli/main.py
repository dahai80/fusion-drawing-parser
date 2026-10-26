import argparse
import json
import logging
import sys

from fusion_drawing_parser import __version__

logger = logging.getLogger(__name__)


def _add_server_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", default="http://127.0.0.1:11491", help="service base url")
    parser.add_argument("--token", required=True, help="bearer JWT from fusion-identity")
    parser.add_argument("--tenant", required=True, help="X-Tenant-Id value (must match token tid claim)")


def _headers(args) -> dict[str, str]:
    return {"Authorization": f"Bearer {args.token}", "X-Tenant-Id": args.tenant}


def cmd_submit(args) -> int:
    import httpx

    body = {}
    if getattr(args, "file", None):
        body["file_path"] = args.file
    if getattr(args, "callback_url", None):
        body["callback_url"] = args.callback_url
    resp = httpx.post(f"{args.url}/v1/parse", json=body, headers=_headers(args), timeout=30.0)
    if resp.status_code != 200:
        logger.error("submit failed: %s %s", resp.status_code, resp.text[:300])
        print(resp.text, file=sys.stderr)
        return 1
    print(json.dumps(resp.json()))
    return 0


def cmd_status(args) -> int:
    import httpx

    resp = httpx.get(f"{args.url}/v1/tasks/{args.task_id}", headers=_headers(args), timeout=30.0)
    if resp.status_code != 200:
        logger.error("status failed: %s %s", resp.status_code, resp.text[:300])
        print(resp.text, file=sys.stderr)
        return 1
    print(json.dumps(resp.json(), indent=2))
    return 0


def cmd_result(args) -> int:
    import httpx

    resp = httpx.get(f"{args.url}/v1/tasks/{args.task_id}/result", headers=_headers(args), timeout=30.0)
    if resp.status_code != 200:
        logger.error("result fetch failed: %s %s", resp.status_code, resp.text[:300])
        print(resp.text, file=sys.stderr)
        return 1
    print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fusion-drawing-parser",
        description="Drawing/scanned-document parsing service",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="run the API server (default)")

    p_submit = sub.add_parser("submit", help="submit a file for parsing (path mode)")
    _add_server_args(p_submit)
    p_submit.add_argument("file", help="file path accessible to the server (inside allowed_input_dirs)")
    p_submit.add_argument("--callback-url", default=None, help="completion webhook url")
    p_submit.set_defaults(func=cmd_submit)

    p_status = sub.add_parser("status", help="query task status")
    _add_server_args(p_status)
    p_status.add_argument("task_id")
    p_status.set_defaults(func=cmd_status)

    p_result = sub.add_parser("result", help="fetch done-task result JSON")
    _add_server_args(p_result)
    p_result.add_argument("task_id")
    p_result.set_defaults(func=cmd_result)

    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        from fusion_drawing_parser.api.app import main as serve_main

        serve_main()
        return 0
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
