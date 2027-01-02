# Seren Nixgate

Personal Kodi repository for a modified build of Seren, with its companion `context.seren` context-menu add-on. Seren finds sources through provider packages. It hosts no content.

This is a personal fork. It is not the official Seren and is not in Kodi's official add-on repository.

## What this build includes

- **Watch services:** Trakt, MDBList, Simkl and WeTrakr, each optional, with scrobbling, lists, calendars and context-menu managers.
- **Account Info:** the same rows for all four watch services (plan, requests used today, watched and rated counts, where the service gives them), and the settings open again on the button you used.
- **Cross-Service Sync:** copies activity between the watch services (off by default).
- **Clean up MDBList In Progress:** lists finished titles that MDBList still shows as in progress and removes the ones you tick (Tools > Sync Tools).
- **Watched Seasons / Watched Episodes:** tick several seasons or episodes in a context menu and mark them watched at once (Trakt, MDBList, Simkl, WeTrakr).
- **Rating popup:** rate a movie or episode on your watch services after watching, as soon as it ends or when you stop, with optional re-rating (off by default).
- **Scrobble notification:** a short notice on scrobble that names a service that failed (off by default).
- **Genre and Sort by:** show one genre of a movie or TV show list, or sort it, from a title's context menu, and optionally remember the choice for each list (all off by default).
- **Skip segments:** intro, recap, credits and preview times from AniSkip, Anime-Skip, TheIntroDB, introdb.app and introhater.com, with one switch for all of them (off until you turn it on); no key needed.
- **Sign-in with QR codes** for the watch services.
- **Daily request limits:** a notice when a service pauses requests, and changes for MDBList, Simkl and WeTrakr made meanwhile can be saved and sent later (the setting is off by default; Trakt changes are not saved).

## Install

1. In Kodi: **Settings -> File Manager -> Add source**, and enter this path:

   `https://minhgi.github.io/repository.seren-nixgate/`

   Give it any name (e.g. "Seren Nixgate") and select **OK**.
2. **Add-ons -> Install from zip file** -> select that source -> `repository.seren-nixgate-1.0.1.zip`.
3. **Add-ons -> Install from repository -> Seren Nixgate -> Video add-ons -> Seren**. `context.seren` installs with it as a required dependency.

   You do not need the original Seren 3.0.62 first. If this step fails or behaves oddly, install 3.0.62 from Kodi's official add-on repository, then retry.

Kodi then checks this repository for updates automatically.

## Provider packages

Provider packages are installed from inside Seren, not from Kodi's add-on browser:

**Seren -> Tools -> Provider Tools -> Manage Provider Packages -> Install Package -> Web Location...**

The current package addresses (a4kScrapers, EasyNews, Orion) are listed in [repository.seren-scrapers](https://github.com/minhgi/repository.seren-scrapers#install).

## Optional: curl_cffi

Only needed for Cloudflare-impersonation scraping on Kodi 22 / Python 3.14. It is a script module, so it does not appear under Video add-ons. Install it with **Add-ons -> Install from zip file -> Web Location...**:

`https://minhgi.github.io/repository.seren-nixgate/repo/zips/script.module.curl_cffi/script.module.curl_cffi-0.15.0.zip`

## Documentation

- User Guide: the `Seren_<version>_User_Guide.docx` file in this repository
- [Seren for Kodi and Trakt](TRAKT.md)
- [Privacy](PRIVACY.md)

**Seren for Kodi uses Trakt but is not endorsed or certified by Trakt.**
