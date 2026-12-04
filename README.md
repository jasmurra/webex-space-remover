# Webex Space Remover

Local Mac app that removes pasted email addresses from two Webex spaces:

- **@cisco.com** → Internal space
- every other domain → Partner space

Each person pastes **their own** Webex moderator token. Tokens and email lists are not saved and are not in this repo.

## Install (coworkers)

You do not need to clone this repository or log in to GitHub.

1. Download **[Webex-Space-Remover.zip](https://github.com/jasmurra/webex-space-remover/releases/latest/download/Webex-Space-Remover.zip)** from the latest [GitHub Release](https://github.com/jasmurra/webex-space-remover/releases/latest).
2. Unzip it and double-click `start.command`.
3. Paste a moderator token and the emails, look up Cisco names if you want, then remove.

Keep the Terminal window open while you use the tool. Later versions install themselves — **Check for updates** on the page, or restart `start.command`. You do not need a new zip after the first install.

Details are in `START HERE.txt`.

## What syncs (and what does not)

| | Shared? |
| --- | --- |
| App code, UI, space IDs | Yes — from GitHub when `start.command` runs |
| Webex token, pasted emails, unchecked people, on-screen results | No — local to that Mac, until the next paste |
| Membership of the two Webex spaces | Live in Webex, not stored in this app |

Two people running the zip do **not** see each other’s paste boxes. They will see the same app after they each pick up a GitHub update. Removals happen in the real Webex spaces, so the next lookup reflects whoever already left.

## Maintainer

Build a coworker zip on the Desktop:

```bash
./share-for-mac.command
```

To ship an update: bump `VERSION` (must be higher than the last release, for example `1.0.2`), commit, and push `main`. Testers get it from **Check for updates** or the next `start.command`. Then run `./share-for-mac.command` and attach that zip to a GitHub Release if you want a fresh first-install file.
