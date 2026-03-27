# GoPro Video Extraction

A Python CLI tool that downloads all your media (videos and photos) from GoPro Plus cloud storage.

## Features

- Authenticates via OAuth2 password grant (no browser required)
- Downloads all videos and/or photos from your GoPro cloud library
- Organises files into `YYYY-MM/` subdirectories by capture date
- Resumes interrupted downloads (range-request support)
- Parallel downloads with configurable worker count
- Filters by media type (`Video` / `Photo`) and date range
- Dry-run mode to preview what would be downloaded
- Token save/load to avoid re-authenticating on repeated runs

## Requirements

- Python 3.9+
- A GoPro Plus subscription with media in the cloud

## Installation

```bash
git clone https://github.com/plpeterkiel-developer/gopro-video-extraction.git
cd gopro-video-extraction
pip install -r requirements.txt
```

## Usage

### Basic — download everything

```bash
python gopro_downloader.py --username you@email.com --password yourpass
```

### Download only videos

```bash
python gopro_downloader.py -u you@email.com -p yourpass --type Video
```

### Download only photos

```bash
python gopro_downloader.py -u you@email.com -p yourpass --type Photo
```

### Filter by date range

```bash
python gopro_downloader.py -u you@email.com -p yourpass \
  --date-from 2024-01-01 --date-to 2024-12-31
```

### Custom output directory and parallel workers

```bash
python gopro_downloader.py -u you@email.com -p yourpass \
  --output /Volumes/MyDrive/GoPro --workers 4
```

### Dry run (list files without downloading)

```bash
python gopro_downloader.py -u you@email.com -p yourpass --dry-run
```

### Save token to avoid logging in every time

```bash
# First run — save the token
python gopro_downloader.py -u you@email.com -p yourpass --save-token token.json

# Subsequent runs — reuse the saved token
python gopro_downloader.py --load-token token.json
```

### Use environment variables instead of flags

```bash
export GOPRO_USERNAME=you@email.com
export GOPRO_PASSWORD=yourpass
python gopro_downloader.py
```

## Output Structure

Files are saved under the output directory (default: `./gopro-downloads/`), organised by capture month:

```
gopro-downloads/
├── 2024-06/
│   ├── GH010123.MP4
│   ├── GH020123.MP4
│   └── GOPR0456.JPG
├── 2024-07/
│   └── GH010789.MP4
└── unknown/
    └── some-file.bin
```

## All Options

```
usage: gopro_downloader.py [-h] [--username USERNAME] [--password PASSWORD]
                           [--type {Video,Photo,All}]
                           [--date-from YYYY-MM-DD] [--date-to YYYY-MM-DD]
                           [--output DIR] [--workers N]
                           [--dry-run]
                           [--save-token FILE] [--load-token FILE]

Authentication:
  --username, -u     GoPro account email. Falls back to GOPRO_USERNAME env var.
  --password, -p     GoPro account password. Falls back to GOPRO_PASSWORD env var.

Filters:
  --type, -t         Media type: Video | Photo | All (default: All)
  --date-from        Only include media captured on or after YYYY-MM-DD
  --date-to          Only include media captured on or before YYYY-MM-DD

Output:
  --output, -o       Destination directory (default: ./gopro-downloads)
  --workers, -w      Parallel download threads (default: 2)

Other:
  --dry-run          Preview files without downloading
  --save-token FILE  Save OAuth2 token to FILE after login
  --load-token FILE  Load OAuth2 token from FILE instead of logging in
```

## Notes

- GoPro does not publish an official REST API for cloud storage. This tool uses the same
  reverse-engineered API endpoints used by several community tools and the GoPro web app.
  Endpoints may change without notice.
- The OAuth2 client credentials used are the public credentials embedded in GoPro's own
  applications and are widely documented in the open-source community.
- Saved token files (`token.json`) contain your access credentials — keep them private
  and do not commit them to version control (they are excluded by `.gitignore`).
