## Daily review on Lark

Once a day this Mac captures memory candidates, a model judges each one, and a Lark card shows the ones it kept. You press one button to accept the card, or drop the few that are wrong. Accepted candidates become ordinary records on this Mac. Publishing to GitHub stays in the terminal (`memsync publish --yes`).

The card shows each kept candidate's full description and body, the model's reason, and one candidate the model dropped, so you can check whether it drops too much. The card holds at most 8 items. Anything left over waits for the next card or for `memsync inbox`.

### Set up the Lark app (once)

Review uses its own self-built app on Lark International (`open.larksuite.com`). Do not reuse another bot's app.

1. In the [Lark developer console](https://open.larksuite.com/app), create a self-built app named `silex-memory`.
2. Under **Add Features**, add the **Bot** capability.
3. Under **Permissions & Scopes**, add these scopes:
   - `im:message:send_as_bot` (send the card and notices to you)
   - `im:message:update` (update the card after a press)
   - `im:message.p2p_msg:readonly` (read the `pair <code>` message you send during pairing)
4. Copy the **App ID** (`cli_...`) and the **App Secret** from **Credentials & Basic Info**.
5. Store the secret in your login keychain. The command asks for the secret, so it stays out of your shell history:

   ```sh
   security add-generic-password -s silex-memory.lark -a <app id> -w
   ```

6. Under **Availability**, make the app available to yourself only.
7. Under **Version Management & Release**, create a version and publish it.
8. Log the judge in. The judge uses its own Codex home under `~/.memu/silex/review/codex-home`, never `~/.codex`:

   ```sh
   memsync review login
   ```

9. Check the setup. The check needs `lark-oapi`, which only the review venv has, so `memsync setup --review` builds (or reuses) that venv, runs `memsync review --check` in it and installs the two agents only when every line passes. Run it now to see the check before pairing: `paired` is expected to fail, so setup leaves the agents uninstalled and exits 1. Pairing, in the next section, comes before you run it again.

   The check uses REST calls to Lark only and opens no long connection. It prints one line each:

   - `secret`: the app secret is readable from the keychain.
   - `app`: Lark issues a tenant token and the app has a bot.
   - `paired`: `config.json` holds your open_id.
   - `judge`: one small judge call on a fixed synthetic candidate succeeds. This spends one small call on the judge's Codex login and sends no data of yours. A failure names the error class, for example `JudgeUnavailable` when the login is missing or expired.
   - `checkout`: the checkout in `config.json` is writable and has no interrupted merge.
   - `index`: the `memu` binary is installed and the local embedding model answers one request. This fails when memU is missing or Ollama is not running.

   An error from the Lark SDK, the judge or the embedding endpoint is reported by its class, never by its text. Before pairing, expect `paired` and `checkout` to fail and the other lines to pass.

### Pair your Lark account

Pairing binds your Lark user to this Mac. Only presses from the paired user are accepted.

1. Run pairing in a terminal at the checkout that should receive the records:

   ```sh
   memsync review pair --app-id <app id>
   ```

   It connects to Lark and prints a 6-digit code.
2. While it waits, go back to the developer console. Under **Events & Callbacks**, in both **Event Configuration** and **Callback Configuration**, choose **Receive events through persistent connection**. Lark saves this choice only while a client is connected, so do it now.
3. Add the event `im.message.receive_v1` and the callback `card.action.trigger`. If the console asks, publish a new version.
4. In Lark, open a direct chat with the `silex-memory` bot and send `pair <code>`.

Pairing accepts the first matching message within 10 minutes. It stops after 3 wrong codes. It writes your open_id, the app ID and the checkout path to `~/.memu/silex/review/config.json` (mode 0600). That file holds no secret.

### Turn on the agents

```sh
memsync setup --review
```

This builds or reuses the review venv, runs `memsync review --check` in it, and installs two LaunchAgents only when every line passes:

- `ai.opensilex.silex-memory.review-daily` runs one review day at the configured hour (default 09:00).
- `ai.opensilex.silex-memory.review-listener` keeps the Lark connection open and applies your presses.

Both run from a read-only, digest-pinned copy of the code under `~/.memu/silex/review/agent/`, with `lark-oapi` installed from hashed requirements into `~/.memu/silex/review/venv/`. Records go to the checkout named in `config.json`, not to the copy.

### What leaves this Mac

- To OpenAI, through the judge's Codex login: each candidate's description and body that passed the local secret scan and did not come from a project in `capture-exclude`, plus your own messages from the conversation piece it came from, with any secret-looking span replaced by `[redacted]`. Assistant replies and tool output are never sent. `memsync review --check` sends one fixed synthetic candidate and nothing of yours.
- To Lark: the kept candidates' text and reasons, one dropped candidate's text and reason per card, the counts, and the host label (default `Mac`, not the host name).
- Nothing else. Logs and the press records under `~/.memu/silex/review/` hold candidate ids and outcomes, never candidate text.

When a judge run fails, its directory under `~/.memu/silex/review/judge/` stays for up to 7 days for diagnosis. It keeps the model's structured output (candidate ids, verdicts and short reasons). It never keeps Codex's raw output streams. A run that succeeds removes its directory at once.

Secrets stay on this Mac. The app secret is in the login keychain. The judge's Codex login is `auth.json` (mode 0600) in its own Codex home.

### When the Mac is asleep

The listener runs on this Mac, so a press while it sleeps cannot be answered. Lark then shows "the target callback service has timed out and there is no response". Nothing is recorded for that press. Wake the Mac and press the button again; the listener reconnects by itself.

### One Mac only

Lark delivers each button press to one connected client at random. If two Macs run review with the same app, each loses about half of the presses. Nothing can detect the second Mac reliably, so install review on one Mac only. `memsync status` warns when the listener receives a press for a card this Mac never sent, which is the usual sign of a second install.

### Re-pair

The listener holds the Lark connection and would take the pairing message, so stop it first:

```sh
launchctl bootout gui/$(id -u)/ai.opensilex.silex-memory.review-listener
memsync review pair --app-id <app id>
memsync setup --review
```

`memsync review pair` refuses to start while the listener is loaded, or while the evolve Lark listener is installed.

### Review and auto-evolve

The weekly auto-evolve digest replaces the daily card's job: turn review off (below) before `memsync setup --evolve host`, or you get both. The evolve card reuses this setup's venv and Lark pairing to send one card a week, so keep the venv and the pairing when you turn the daily agents off.

With `memsync setup --evolve host --lark`, the evolve card gets retract and restore buttons, answered by the evolve listener (`ai.opensilex.silex-memory.evolve-listener`). It uses the same app, so the one-Mac rule above applies to it too: the evolve installer refuses while either review agent is installed, and `memsync setup --review` and `memsync review pair` refuse while the evolve listener is installed. Rerun `memsync setup --evolve host` without `--lark` to remove it.

### Turn review off

```sh
memsync/bin/install_review_agents.py --remove
```

Use this to stop review alone. It stops both agents and deletes their plists. It confirms that launchd has unloaded each job before it deletes the plist, and keeps the plist when it cannot. The code copies, the venv, the review state and `config.json` stay under `~/.memu/silex/review/`. `memsync uninstall --yes` removes both agents along with the rest of what setup wrote, and keeps your store and the review state. To also remove the secret, run `security delete-generic-password -s silex-memory.lark -a <app id>`. Pending candidates stay reviewable with `memsync inbox`.
