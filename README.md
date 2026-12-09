# YT Downloader

A local YouTube downloader webapp powered by yt-dlp.

## Setup

1. Install dependencies:
   ```
   pip install -r requirements.txt
   ```

   Make sure ffmpeg is installed (needed for merging video+audio):
   - **Windows**: Download from https://ffmpeg.org/download.html, add to PATH
   - **Linux/Ubuntu**: `sudo apt install ffmpeg`
   - **macOS**: `brew install ffmpeg`

2. Run the app:
   ```
   python app.py
   ```

3. Open http://localhost:5730 in your browser.

## Notes
- Uses yt-dlp under the hood, therefore supports all sites yt-dlp supports [*see full supported sites*](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md)


## License
MIT License
[Read full license text here](LICENSE)
