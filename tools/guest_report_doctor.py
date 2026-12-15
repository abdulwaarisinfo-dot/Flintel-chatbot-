#!/usr/bin/env python3
"""Says whether guest reports can run in THIS environment and, if not, exactly why. Run it where the app runs (e.g. the Render shell):

    python3 tools/guest_report_doctor.py

Checks, in order: GUEST_REPORTS_ENABLED, GUEST_REPORT_IP_SALT (present and 16+ characters - the value is never printed), the optional LLM switch, the
database connection, and the guest-report indexes (this step CREATES the missing indexes on flintel_guest_reports / flintel_guest_report_counters,
which is the same thing the app does on its first request). It reads/writes no report data and sends no request to any website or model.
Exit code 0 = ready (or intentionally off), 1 = switched on but not able to run. Output contains setting NAMES and yes/no answers only."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def diagnose(guest_report=None) -> tuple:
    """-> (exit_code, [lines]). `guest_report` is injectable for tests."""
    import guest_report as gr_mod
    gr = guest_report or gr_mod
    lines = []
    state, reason = gr.readiness()
    lines.append(f"GUEST_REPORTS_ENABLED : {'true' if gr.enabled() else 'false / not set'}")
    lines.append(f"GUEST_REPORT_IP_SALT  : {'set, long enough' if gr.salt_ok() else 'MISSING or shorter than 16 characters'}")
    lines.append(f"GUEST_REPORT_LLM_ENABLED: {os.getenv('GUEST_REPORT_LLM_ENABLED', '(default: true)')}")
    if state == "disabled":
        lines.append("RESULT: OFF on purpose. /get-leads uses the old sign-in/profile flow. Set GUEST_REPORTS_ENABLED=true (and the salt) to turn reports on.")
        return 0, lines
    if state == "misconfigured":
        lines.append(f"RESULT: NOT READY - configuration ({reason}). The form shows 'try again in a minute' and logs the reason.")
        return 1, lines
    store = gr.default_store()
    if store is None:
        err = gr.store_error or {}
        lines.append(f"DATABASE/INDEXES      : FAILED at stage '{err.get('stage', '?')}' - {err.get('type', '?')}: {err.get('detail', '')} "
                     f"{('(' + err['index'] + ')') if err.get('index') else ''}".rstrip())
        lines.append("RESULT: NOT READY - storage. Check MONGODB3 / MONGODB_DB and that the database user may create indexes.")
        return 1, lines
    lines.append("DATABASE/INDEXES      : ok (reports + counters indexes exist)")
    lines.append("RESULT: READY. A valid URL on /get-leads starts a report and redirects to /report/<id>.")
    return 0, lines


def main() -> int:
    code, lines = diagnose()
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
