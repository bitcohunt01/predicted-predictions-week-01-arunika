"""Sandbox entrypoint for Arunika Predictions Quality.

predicted-predictions-week-01: offline and secret-free by design, this
copies the bind receipt PREDICTED.json from the repository root (/bot in
the sandbox) to /output/PREDICTED.json, byte for byte. The live bot is
bot.py on the entrant's own machine.
"""

import os
import shutil
import sys


def main():
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    if not os.path.isdir(bot_dir):
        # Local dry-run from a plain checkout; sandbox /bot wins if present.
        bot_dir = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(output_dir, exist_ok=True)
    try:
        shutil.copyfile(os.path.join(bot_dir, "PREDICTED.json"),
                        os.path.join(output_dir, "PREDICTED.json"))
    except OSError as exc:
        print("PREDICTED.json copy failed: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
