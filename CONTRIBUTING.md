# Contributing

Issues and pull requests are welcome. This is a demo kit maintained in spare time: there is no support
commitment and no guaranteed response time (see the "Provided as is" note in the [README](README.md)).

## Never share secrets

Do not put `.env` contents, passwords, connect strings or database host names into issues, pull requests,
logs or screenshots. Replace them with placeholders.

## Security issues

Do not open a public issue for a security problem. Report it privately through GitHub's private
vulnerability reporting (the repository's **Security** tab → **Report a vulnerability**).

## Reporting a bug

Include:

* the commit you are on (`git rev-parse --short HEAD`),
* the database: 4 or 8 ECPU, or Always Free, and the version `./mlg.sh conntest` prints,
* the output of `./mlg.sh check`,
* what you did, what you expected, what happened.

## Pull requests

* One topic per pull request.
* Keep the RUNBOOK and the UI steps in sync: `python tools/check_runbook.py` must pass
  (it needs the packages from `requirements.txt`).
* Test against a real Autonomous AI Database 26ai and say which size (4 / 8 ECPU, Always Free).
* Changes to workload rates, worker counts or scenarios must say on which database size they were measured
  and what was measured. The presets are tuned on exactly these sizes; unmeasured numbers do not go in.
* Only publicly documented Oracle and MongoDB interfaces; no proprietary code or material.

## Licensing of contributions

The kit is licensed under the Universal Permissive License (UPL), Version 1.0 (see [LICENSE](LICENSE)).
By submitting a contribution you agree that it is licensed under the same license (inbound = outbound).

Sign off every commit (`git commit -s`). The `Signed-off-by:` line certifies that you have the right to
submit the contribution under that license, as described in the Developer Certificate of Origin
(<https://developercertificate.org/>).
