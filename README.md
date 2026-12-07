# claude_synchro

Control Claude Code from your phone. When Claude finishes a response:

1. A **Stop hook** builds a short summary of what Claude just did.
2. The summary goes to your **Telegram bot**, so you get a notification on every device signed in to Telegram: phone, desktop and web.
3. The hook **waits for your reply**.
4. Your reply is handed back to Claude as its next instruction, and Claude keeps working. When it finishes, you get the next summary, and so on.

```
you: "change the star icon to blue"
Claude: ...does it... "I changed the star icon to blue."
📱 🤖 Claude finished — myapp
   I changed the star icon to blue.
   [▶️ Continue] [✅ Done]
you (on phone): "now make it 20% bigger"
Claude: ...keeps working...
```

## Requirements

- [Claude Code](https://claude.com/claude-code)
- Python 3.9 or newer (no packages to install)
- Telegram on your phone, and optionally on your desktop

## Setup (about 2 minutes)

**Every user needs their own Telegram bot.** A bot is free and private to you: only the chat that runs `setup` gets your summaries, and only that chat's replies reach your Claude.

### 1. Create your own bot

1. In Telegram, search for **@BotFather** (the official bot, with a blue check mark) and open a chat.
2. Send `/newbot`.
3. Choose a display name, such as `My Claude`.
4. Choose a username. It must end in `bot` and be unique, such as `alex_claude_bot`.
5. BotFather replies with a **token** like `123456789:AAH...`. Copy it.

> Keep the token secret: anyone who has it controls your bot. If it leaks, send `/revoke` to BotFather and run `setup` again.

### 2. Connect it and install the hook

```
git clone https://github.com/OkabiDor/claude_synchro.git
cd claude_synchro
python synchro.py setup     # paste your token, then send your bot the one-time code it shows
python synchro.py test      # optional: you get a test message; reply to it
python synchro.py install   # adds the Stop hook to ~/.claude/settings.json
```

`setup` shows a random one-time code. Only the chat that sends that exact code is linked, so a stranger who finds your bot can't take it over during setup.

`setup` saves the token and your chat id in `~/.claude-synchro/config.json`, in your home folder, never in this repo. `install` backs up your existing `settings.json` first.

### 3. Use it

Start a **new** Claude Code session and give it a task. When Claude finishes, your phone buzzes.

On macOS or Linux, use `python3` in place of `python` if needed.

## Replying

| On your phone | What happens |
|---|---|
| Type any message | Claude gets it as its next instruction |
| Tap **▶️ Continue** | Claude is told to "continue with the next step" |
| Tap **✅ Done**, or send `stop` / `done` | Claude stops normally |
| No reply within `wait_seconds` (30 min) | Claude stops normally |

**Several sessions at once:** use Telegram's *Reply* on a specific notification to send your message to that session. A message that isn't a reply goes to the session that notified you most recently.

## Commands

```
python synchro.py on | off     pause or resume without uninstalling
python synchro.py status
python synchro.py uninstall    remove the hook (a backup of settings.json is kept)
```

## Configuration: `~/.claude-synchro/config.json`

| key | default | meaning |
|---|---|---|
| `wait_seconds` | 1800 | how long to wait for a reply. Run `install` again after you change it, because the hook's timeout comes from this value. |
| `summary_mode` | `auto` | `raw` sends Claude's last message, trimmed. `claude` always summarizes it with `claude -p --model haiku`. `auto` summarizes only messages longer than 600 characters. |
| `summary_max_chars` | 1200 | maximum length of a notification |
| `stop_words` | stop, done, … | replies that end the loop |

The log is in `~/.claude-synchro/synchro.log`.

## Security

Your bot is public in Telegram's search, so anyone can find it and message it. claude_synchro makes sure that doesn't matter:

- **Only you can instruct Claude.** A message or button press is used only if it comes from you, in your private chat with the bot. Strangers, groups, channels, other bots and forged button presses are ignored without any reply, so a stranger can't even tell whether the bot is active.
- **Only you receive Claude's output.** The bot sends messages to your linked chat id and to no one else.
- **Old messages are ignored.** Only replies written after a summary was sent count.
- **The token goes only to Telegram.** It is sent only to `https://api.telegram.org`. A test override accepts nothing but `localhost`. The token is removed from every log line and error message.
- **Local files are private.** On macOS and Linux, `~/.claude-synchro/` is set to mode `700` and its files to `600`. On Windows, your user profile folder is already private to you.
- **Nothing personal is in the repo.** The test suite fails if any commit contains a bot token, an email address that isn't a GitHub noreply address, a personal home path, or a local config file.

Telegram itself can read your bot chats: bot chats aren't end-to-end encrypted.

## Tests

```
python -m unittest discover -s tests -v
```

The tests run the real hook against a fake Telegram server, so they need no bot and no network. They cover stranger messages, forged buttons, group messages, stale messages, hijacking the pairing step, token leaks, network failures, routing between several sessions, and the repo checks above.

## Notes

- **While the hook waits, the terminal is blocked** (Claude is "stopping"). To work at the computer, tap Done, wait for the timeout, or run `python synchro.py off` before you start the session.
- If anything fails (no network, Telegram down), the hook lets Claude stop normally. It never breaks a session.
- Your bot token and chat id stay on your machine. Messages go through Telegram's servers.
