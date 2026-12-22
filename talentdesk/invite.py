import asyncio
import os
import sys

from talentdesk.adapters.outbound.postgres.database import init_db
from talentdesk.application import accounts
from talentdesk.application.errors import ApplicationError
from talentdesk.bootstrap import wire


async def _link(email: str) -> str:
    wire()
    await init_db()
    token, _ = await accounts.create_link(email, "command line")
    return f"{os.getenv('APP_URL', 'http://localhost:4200').rstrip('/')}/set-password#{token}"


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m talentdesk.invite EMAIL")
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        try:
            link = runner.run(_link(sys.argv[1]))
        except ApplicationError as exc:
            sys.exit(f"{exc.detail} Or put the email in TEAM_ADMINS.")
    print(f"Open this link once to choose a password:\n{link}")


if __name__ == "__main__":
    main()
