# Privacy Policy — Seren for Kodi

Last updated: 2026-12-01

"Seren for Kodi" is the name of the Trakt API app used by a set of free, open-source Kodi add-ons: Seren, TMDb Helper and Account Manager. They are written and maintained by an individual developer (GitHub: [@minhgi](https://github.com/minhgi)). This page explains what the add-ons do with your data.

## Short version

- The add-ons run inside your own Kodi installation. The developer does not run a server for them and **does not receive your Trakt data, tokens, watch history or any other personal data.**
- The add-ons contain no advertising and no analytics or tracking of the developer's own.
- You can disconnect your Trakt account and delete everything the add-ons stored at any time.

## What the add-ons do with Trakt

You sign in with Trakt's device-code flow: the add-on shows a code, you enter it at the Trakt activation page and approve access. After that, and only for the features you use, the add-ons talk to the Trakt API on your behalf to:

- read your Trakt profile and settings,
- read and update your watch history, watched progress, watchlist, collection, favorites, ratings and custom lists,
- send scrobbles (what you are playing, and how far you got) so Trakt can record playback progress.

Trakt data is used only to give you these features inside Kodi. It is not sold, shared with advertisers, or used to build a dataset.

## What is stored, and where

Everything is stored on your own device, in Kodi's add-on data folders:

- your Trakt access token and refresh token (in the add-on settings files),
- cached copies of Trakt data (for example your history and lists) in local databases, so the add-ons do not have to ask Trakt for the same thing repeatedly.

None of this is uploaded to the developer. If you use Account Manager, it copies your sign-in between the add-ons on the same Kodi installation so you only have to authorize once.

## Other services

To show movie and TV information and artwork, and for features you choose to turn on, the add-ons also contact other third-party services (for example metadata and artwork providers, and optional streaming or debrid services you configure with your own account). Those requests go straight from your device to those services and are covered by their own privacy policies, not this one.

If you turn on syncing with another service, the add-ons copy your own watch history and lists between your own accounts at your request. They do not share your Trakt data with anyone else.

## Keeping and deleting your data

- **Disconnect:** sign out in the add-on, and/or revoke "Seren for Kodi" in your Trakt account under connected apps. Access stops when you revoke it.
- **Delete local data:** uninstall the add-ons and delete their folders under Kodi's `userdata/addon_data` directory. That removes the tokens and cached data.
- **Data held by Trakt** (your Trakt account and history) is managed by Trakt. See the [Trakt Privacy Policy](https://trakt.tv/privacy) to request export or deletion.

## Children

The add-ons are not directed at children. Trakt's own age requirements apply to your Trakt account.

## Changes

If this policy changes, the new version will replace this page and the date at the top will be updated.

## Contact

Questions or deletion requests: open an issue at [github.com/minhgi/repository.seren-nixgate/issues](https://github.com/minhgi/repository.seren-nixgate/issues) or contact the developer through [github.com/minhgi](https://github.com/minhgi).

---

Seren for Kodi uses Trakt but is not endorsed or certified by Trakt.
