name: post
on:
  schedule:
    - cron: "0 */6 * * *"
  workflow_dispatch:
    inputs:
      magnet:
        description: "Exact magnet to post"
        required: false
      query:
        description: "Search term (apibay, movie category)"
        required: false
      limit:
        description: "How many items"
        required: false
        default: "1"
concurrency:
  group: poster
  cancel-in-progress: false
permissions:
  contents: write
jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 350
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: true
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - name: install binaries
        run: |
          sudo apt-get update
          sudo apt-get install -y --no-install-recommends aria2 ffmpeg
          aria2c --version | head -1
          ffmpeg -version | head -1
      - name: install python deps
        run: |
          python -m pip install --upgrade pip
          pip install kurigram libtorrent feedparser requests
      - name: run
        env:
          API_ID: ${{ secrets.API_ID }}
          API_HASH: ${{ secrets.API_HASH }}
          BOT_TOKEN: ${{ secrets.BOT_TOKEN }}
          CHANNEL: ${{ secrets.CHANNEL }}
          TMDB_KEY: ${{ secrets.TMDB_KEY }}
          QUALITY: "1080p"
          MAX_MB: "1800"
          SERIES: "1"
          LIMIT: ${{ github.event.inputs.limit || '1' }}
          MAGNET: ${{ github.event.inputs.magnet }}
          QUERY: ${{ github.event.inputs.query }}
        run: python poster/post.py
      - name: persist state
        if: always()
        run: |
          git config user.name "poster-bot"
          git config user.email "bot@users.noreply.github.com"
          git add state.json
          git commit -m "state $(date -u +%FT%TZ)" || echo "no state change"
          git push
