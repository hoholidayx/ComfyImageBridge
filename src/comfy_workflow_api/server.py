"""CLI entry for the active platform's MCP server."""
from .platforms import host


def main(argv=None):
    return host.gateway_main(argv)


if __name__ == '__main__':
    main()
