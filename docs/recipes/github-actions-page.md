# Recipe: page the owner when a GitHub Actions job fails

The runner must be self-hosted and run as the same user as the phone service, on the machine next to the phone
(the control and audio sockets are local). A hosted runner cannot reach them, and nothing here opens a port.

```yaml
name: deploy
on: { push: { branches: [main] } }
jobs:
  deploy:
    runs-on: [self-hosted, phone]
    steps:
      - uses: actions/checkout@v4
      - run: ./deploy.sh
      - name: Page the owner on failure
        if: failure()
        id: page
        env:
          RUN: ${{ github.run_number }}
          REF: ${{ github.ref_name }}
        run: |
          set +e
          choice=$(~/sparephone/bin/sparephone page --severity high \
            --choice "roll back" --choice "leave it" \
            "Deploy $RUN failed on $REF")
          echo "code=$?" >> "$GITHUB_OUTPUT"
          echo "choice=$choice" >> "$GITHUB_OUTPUT"
      - name: Act on the answer
        if: failure() && steps.page.outputs.choice == 'roll back'
        run: ./rollback.sh
```

Notes:

- Pass only values you trust as the message (a run number, a branch name). A pull request title or commit message
  is attacker-controlled text; the pager treats it as data, but it still gets read to the owner.
- The step must not fail the job a second time: `set +e` keeps the exit code in `code`. Exit 10 (no answer), 11
  (refused) and 12 (busy) mean nobody confirmed anything; do not roll back on them.
- Only the exact phrase on stdout (`roll back`) triggers the action. Compare it exactly.
- The hourly limits apply: three pages an hour by default, and the service's own call and text limits on top.
- Untested on a real runner or a real call.
