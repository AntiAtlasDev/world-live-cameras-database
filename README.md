# World Live Cameras Database

This repository publishes a JSON catalog for the World Live Cameras Android app.

## Current collectors

- Caltrans CCTV (California, 12 districts) — public official JSON feeds.
- Ontario 511 — requires `ONTARIO_API_KEY`.
- TfL JamCams — public TfL Unified API endpoint; optional `TFL_APP_KEY`.
- Transport for NSW — requires `NSW_API_TOKEN`.

The collector is deliberately conservative: a record is published only when it has a valid name, coordinates, HTTPS URL, and a successful bounded stream probe. A failed provider fetch does not erase that provider's previously published records.

This is **not** a universal crawler and cannot find every public camera on the internet. It uses known public/official catalogs. Additional providers can be added as separate adapters after their API format and reuse terms are checked.

## Install

Upload the files in this ZIP to the root of your GitHub repository, preserving folders.

Then open **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret name | Purpose |
|---|---|
| `ONTARIO_API_KEY` | Ontario 511 API |
| `TFL_APP_KEY` | Optional TfL API key |
| `NSW_API_TOKEN` | Transport for NSW API |

Do not place keys in source files, JSON, README, or the Android APK. Since credentials were previously included in an Android source file shared in chat, rotate those credentials with their providers and add only the new values as GitHub Secrets.

## Run

Open **Actions → Update camera database → Run workflow**.

The workflow also runs every 6 hours. The output is:

`data/cameras.json`

Raw JSON URL:

`https://raw.githubusercontent.com/AntiAtlasDev/world-live-cameras-database/main/data/cameras.json`

## JSON fields

`id`, `name`, `country`, `city`, `category`, `streamUrl`, `latitude`, `longitude`, `streamType`, `attribution`, `sourceUrl`, `imageUpdateIntervalMinutes`.

## Important

A successful HTTP response does not prove that a camera is publicly viewable in every country or that the provider permits redistribution. Review provider terms and attribution requirements before expanding distribution. The first Android integration should merge remote cameras with the app's existing built-in cameras rather than replacing them.
