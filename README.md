# Copperminer – A Gallery Ripper

A hassle-free GUI tool to recursively download full-size images from any Coppermine-powered gallery—plus other sites using a simple rules engine (ThePlace2 and LiveJournal photos included). No thumbnails, no junk—just the real full-size images, organized in folders to match the site’s gallery structure. Perfect for backing up fan galleries before they disappear.

## Features

- Point-and-click GUI — No command line needed, always-on dark mode
- Intelligent discovery — Enter any gallery root or album URL (supports Coppermine and rule-based sites like ThePlace2 or LiveJournal photos)
- Album tree — Finds and displays all real albums for selection, ignoring “Last uploads”, “Most viewed”, and other virtual/special albums
- Optional special galleries toggle — Include “Last uploads”, “Most viewed”, etc. only when you want them
- Preserves structure — Downloads images into folders/subfolders that match the gallery’s layout
- Download progress & log — See what’s happening at every step
- Select/Unselect all and Stop buttons — Quickly manage or cancel downloads
- Resizable log panel — Drag to change how much space the log uses
- 4chan support — Browse live boards/threads, download native attachments and direct media-file links in post comments (including Catbox videos), and automatically look for expired threads in supported third-party archives. Restore surviving originals into the existing 4chan folder and import browser-saved archive API JSON when automated metadata access is denied
- Instagram support — Select posts, Reels, stories, individual highlights, tagged posts and profile pictures, with optional session reuse and metadata sidecars.
- AvPGalaxy support — Discover movie gallery indexes and direct-image albums, following album pagination and extracting full-size links without per-image page requests
- IMDb support — Download complete title/person photo galleries, individual media viewer photos, and combined title/person/image-type selections at original resolution
- Yandex Images support — Paste a keyword/search phrase, an image URL, or a Yandex Images search URL; preview thumbnail results, sort by resolution/size/domain/title, follow similar-image searches, download the original/highest-resolution candidate URLs Yandex exposes, and import saved Yandex HTML when direct requests hit a CAPTCHA
- Adaptive scraping engine — Handles custom Coppermine themes, multi-page albums, custom anti-hotlinking, and referer requirements
- Smart caching engine — Saves each page and image list with ETag/Last-Modified info. Quick scans reuse fresh pages and revalidate stale entries using a conditional GET.
- History dropdown — Quickly reopen recently scanned galleries from cache
- Polite request pacing — Optional per-host pacing for discovery and downloads; atomic scheduling across workers, with adaptive cooldown after throttling
- Windows double-click support — via `start_gallery_ripper.bat`
- One-click self-update from Git — pull new commits and restart automatically
- Compatible with Python 3.10+

### 4chan and archived threads

Enter `4chan` to browse live boards, or paste a direct 4chan thread URL,
for example `https://boards.4chan.org/b/thread/956335738`. Each live thread
is requested **once** for both its subject and attachments. A live API 404/410
indicates that a thread is no longer available from 4chan; Copperminer then
automatically requests metadata from archived.moe and, for `/b/`, tries
TheBArchive if the first archive is unavailable. Live 403/429 responses and
other errors are reported rather than mistaken for expiration.

You can also paste an archive thread URL directly:
`https://archived.moe/b/thread/956262976/#956262976` or
`https://thebarchive.com/b/thread/956262976/`. Successful archive discovery
shows the available original-media candidates and keeps the retrieved
metadata in memory for downloads. It does **not** contact the same metadata
API a second time when you press **Start Download**.

Metadata media links are resolved relative to the archive host that supplied
them, so TheBArchive paths are not incorrectly treated as archived.moe URLs.
When importing JSON saved using **Open /b/ alternate API**, the application
remembers which host supplied that file. The official 4chan metadata API is
also paced to at most one request per second, as required by its
[API rules](https://github.com/4chan/4chan-API). Official 4chan API
requests do not inherit the unrelated LiveJournal Referer header used
elsewhere in the application.

In addition to attached media, Copperminer scans the comment text and link
anchors of **every post** for direct HTTPS file URLs. For example,
`https://files.catbox.moe/cc1p6m.mp4` downloads alongside the native
attachments; repeated links are queued once, and conflicting filenames receive
a deterministic URL-based suffix. Supported file types include common images,
videos, audio, PDF and archives (ZIP/RAR/7z). Web pages, indirect hosting
pages, executables, and non-HTTPS/local-network URLs are not downloaded.
Downloads follow the same pacing and stop controls, reject non-media HTML
responses and unsafe redirects, and apply minimum image-resolution filtering
to recognized images. Archive JSON comment fields are scanned when available;
an archive cannot recover links omitted from its saved metadata. File URLs
must still be accessible from the current network.

Files are saved under `4chan/<board>/<sanitized subject> <thread ID>`.
When exactly one existing folder with the same board and thread ID exists,
archive recovery adds files to it even if the subject has changed. Existing
original filenames are skipped, and missing originals are never replaced
by thumbnails. When multiple folders match, Copperminer does not arbitrarily
choose one.

**If both archive APIs deny automated requests:** These sites may enforce
Cloudflare verification or disable API access for automated clients. A
HTTP 403 is not a zero-image result and Copperminer will report the block.
With the *live or archived thread URL* still in **Gallery Root URL**:

1. Click **Open archive API**. For `/b/`, the **Open /b/ alternate API** button
   opens TheBArchive's metadata endpoint if archived.moe is unavailable.
2. If your browser displays valid JSON (not a verification page or HTML),
   save the JSON response locally.
3. Click **Import saved thread JSON**. Copperminer verifies the thread ID and
   board metadata where supplied, then uses that snapshot for both discovery
   and download without retrying the blocked metadata endpoints.

The manual import does not bypass a site's restrictions; if neither archive
will provide valid metadata even in a browser, retrieval remains unavailable.
A successful metadata lookup also does not guarantee that full-size files
still exist. Copperminer attempts original-media URLs (including linked
full-image hosts), validates sizes and MD5 checksums when available, and
does not silently substitute thumbnails or HTML error pages. Archive
support applies to individual threads; it does not index archived board
catalogs.

### Yandex Images Usage

Paste a keyword/search phrase such as `forest`, a direct image URL, or an existing `yandex.com/images/search?...` URL into **Gallery Root URL** and click **Yandex Search**. You can also type `yandex:forest` and click **Discover Galleries** directly. Copperminer detects whether the input is text search or reverse-image search, then opens a sortable Yandex result overview with thumbnails, known resolution, known file size, source domain, and result actions.

Use **Similar** on any card to run a new Yandex reverse-image search from that result, matching Yandex's similar-picture workflow. Use **Select for download**, **Select visible**, or the normal album tree selection to choose results, then start the download. Downloads try Yandex's original/direct image candidates first and fall back through lower-priority preview URLs only if the original candidate fails.

The **Probe sizes** button sends HEAD requests for visible cards that do not expose file-size metadata in Yandex's page data, then updates file-size sorting for those cards.

If Yandex redirects automated requests to a CAPTCHA page, Copperminer now treats that as a blocked search instead of a fake zero-result discovery. It retries alternate Yandex hosts by default. If you explicitly enable **Reuse Yandex browser cookies**, and `browser-cookie3` is installed, Copperminer can also make a best-effort retry with local Yandex cookies from Chrome, Edge, Firefox, Brave, Chromium, or Opera. If Yandex still blocks the request, open the logged request URL in your browser, solve the challenge, save the result page as HTML, then use **Yandex HTML** to import that saved page. The imported page uses the same parser, preview grid, sorting, and download pipeline.

### Coppermine discovery interrupted by access restrictions

Some galleries deny requests after a crawl has begun. If a Coppermine category
returns HTTP 403 or 429, Copperminer stops requesting further pages from that
host during the same discovery. Previously found categories and albums are
retained; categories visible in their parent listing but not yet accessible are
kept as **[incomplete]** placeholders, rather than silently disappearing.
An incomplete discovery is explicitly reported in the log and is not treated
as a fully refreshed cache. Subsequent discoveries retry incomplete branches.
A successful future crawl replaces stale placeholders with real albums.

Coppermine navigation menus and breadcrumbs can link to ancestor or already
visited categories. These links are ignored as navigation rather than being
inserted as duplicate or `[incomplete]` descendants. Only genuinely
unavailable category pages or other interrupted fetches make the discovery
incomplete. Old category-tree caches from versions that misclassified
navigation links are discarded automatically; their cached HTML pages remain
available for revalidation.

This does not bypass a site's access policy or reveal albums that could not be
retrieved. If access has already been denied, do not repeatedly rerun discovery.
Wait for the restriction to expire or contact the site's administrator.

### Minimum image resolution

Enable **Skip undersized images** and configure **Minimum width** and
**Minimum height** (pixels) before starting a download. The default thresholds
are 512 × 512 pixels and the filter is disabled until selected. An image must
meet **both** thresholds. For example, 419 × 594 fails the default minimum
because its width is below 512. On Coppermine galleries, Copperminer
first reads explicit **original-image dimensions** supplied in album thumbnail
tooltips/captions, when available. Photos that fail either threshold are
excluded from the download queue **without any additional image request**.
The filter never mistakes the displayed thumbnail's HTML width/height
attributes for the original image resolution. The same cached album can be
reused with different thresholds without permanently dropping candidates.

For images lacking reliable page metadata, Copperminer inspects image
headers while streaming and closes the connection early when the resolution
fails, instead of transferring the entire file. Some formats put metadata
later in the stream; the final decoded-file check remains the fallback.
Literal-space and percent-encoded-space URL aliases are deduplicated. Generated
Coppermine thumbnail URLs are skipped when a minimum resolution is active,
and a confirmed undersized full-size original does not trigger a redundant
display-page retry. Distinct higher-resolution candidates can still be
retried when the first original is missing.

A candidate rejected for size is removed without leaving a partial file.
Resolution filtering applies to new image downloads across supported
adapters, including 4chan archives; videos are not filtered. Existing
downloaded files are never removed or replaced.

Pixel dimensions do not measure sharpness, compression artifacts, lighting or
aesthetic quality. A separate manual review is still needed for curated datasets.

### Instagram browser capture

Use **Browser capture** when Instagram's metadata APIs are unavailable. This
mode uses the signed-in Chrome account to navigate requested targets and
capture media metadata from ordinary site responses. It does not replay
metadata requests. The existing quality-selection, HDR, validation and
archive index code processes the captured representations.

1. Reload the unpacked extension in `chrome://extensions` after updating.
   Open any signed-in Instagram tab for account verification.
2. Select **Browser capture**, enter a target URL and start discovery. Open
   the extension, select the tab, enable automatic navigation, and enter
   the connection code. Consent remains in effect until disconnection. Opening stories may mark them
   as viewed.
3. Copperminer opens and scrolls the requested profile automatically. It
   visits its Reels and tagged tabs and follows story/highlight links
   exposed on the profile. Select the resulting albums and download.
4. For additional profiles, enter their URLs in Copperminer and discover
   again. No manual capture buttons or new pairing are required while the
   connection is active. Automatic capture keeps its dedicated renderer
   active through a debugger-session setting without selecting the tab.
   The site can still withhold older pages or metadata.

If automatic navigation is not enabled at pairing, manual capture remains
available for the exact target page. The selected tab and connection page
must remain open. With automatic navigation enabled, the extension creates
one muted inactive tab in the connection window by default. Selecting that
tab hands control to you. The optional separate-window mode creates a
window with an active, muted worker tab. Adding another tab to that window,
switching to another tab in it, or moving the worker relinquishes ownership.
Neither mode navigates your existing browsing tabs. The debugger's renderer
setting is scoped to the capture lease and ends when Chrome detaches.
Automatic scroll and media-pause operations are dispatched by the tab owner
against the verified document. Chrome does not provide an atomic operation
that combines a tab ownership check and a renderer mutation. Verified profile records can be retained when the original
account document is still available. The extension releases the page between jobs
and closes its worker at disconnect. Chrome displays its debugging notice
during capture. It scrolls the actual collection container and can re-enter
a stalled boundary when Instagram indicates more pages. Background
throttling or visibility-dependent loading can still limit discovery. A
profile redirect, missing metadata or a stalled page does not establish
exhaustion. A tagged-grid permalink can corroborate matching metadata from a
recognized tagged-feed response when explicit tag fields are absent.
Capture stops on authentication rejection, rate limiting, target or account
changes, or cancellation. Only matching media metadata is exported; cookies,
headers and raw responses remain in Chrome.

A stable visible page end is not proof of complete history. Captured albums
remain partial. Discovery streams matching media into a temporary disk-backed
index, so a profile can exceed the browser's per-batch limits. Automatic scans
stop on stalled progress, request timeouts, access restrictions or cancellation.
Completed files remain indexed in the existing archive. The temporary discovery
index is retained for the current plan; rediscovery is required after restarting
Copperminer. Stories and highlights not linked by the profile may require their
own URLs.

When downloading selected albums in automatic mode, Copperminer opens the detail
page for new posts and incomplete carousels. One browser request can run
ahead of the archive writer. Stories and highlights take priority. Consecutive
post details can share a verified debugger lease parked on a blank document.
The extension checks the lease and outstanding metadata before each handoff;
cancelled debugging, account changes and access restrictions stop the job. The writer merges offered variants
and validates the selected representation. Quick scan can reuse a previous
successful detail check for the same viewer, identical collection metadata
and unchanged indexed files. A new detail-only variant cannot be detected
on a cache hit. Disable Quick scan and rediscover to check all details again.
The archive stores versioned fingerprints and file references for this check,
without persisting signed links in the new table. Owner-avatar changes do not
invalidate post proofs. Unknown changes to representation URLs remain cache
misses because their effect on the returned bytes is not established.
Verification facts are tied to the local file generation; changed or legacy
files are inspected again before reuse. This detects ordinary file changes,
not adversarial tampering that preserves filesystem generation attributes.
Proof-miss reasons are included in diagnostics. Expired media URLs trigger
a targeted refresh rather than a full profile rescan. If the site no longer
delivers the media, or returns an access restriction, the entry or job is reported
incomplete. Normal Stop retains already verified capture records when possible.
The local bridge polls and acknowledges commands in the extension service
worker. Lost loopback acknowledgements can be retried without repeating site
navigation. If the local connection ends during a download, start Download
again and pair Chrome with the same account and automatic navigation enabled.
The existing discovery plan and verified files can be reused. Access
restrictions and identity changes still require fresh discovery.
Diagnostics report unique indexed entries by collection, pagination coverage,
document visibility, rendered tile counts, actual scroll movement, attempted
scroll writes, maximum scroll range and recognized pagination signals,
navigation and quiet time, response and attachment counts, lease recoveries,
unmatched tagged metadata, detail requests, changed selections, archive hits,
transfer and verification time. Failure diagnostics identify the capture stage.
Timings overlap. A changed URL can
change a selection without changing its bytes. These counts do not establish
a quality difference or complete coverage. Live site compatibility and
availability of original-quality representations are not guaranteed.

### Request pacing

**Coppermine safety defaults:** Coppermine galleries always enforce a shared
minimum of **3 seconds** between requests to the same host, including category
pages, album pages, and image downloads. A small amount of jitter helps avoid
bursts from different download workers. Coppermine downloads use **one worker**
regardless of the general Workers slider, so image transfers are not initiated
in parallel by a single download job. This reduces load; it does not guarantee
that a site's anti-bot policy will allow automated downloads.

During discovery, Copperminer reads album image counts from category listings
or verified cached values, rather than requesting every album merely to count
its images. Missing counts appear as `?` until the album is visited for
downloading. Cached pages are revalidated with a single conditional GET, never
a HEAD request followed by a GET. The **Stop** button cancels pending
Coppermine requests and pacing waits without visiting additional categories.
A cached page that receives HTTP 403/429
does not mask the access failure. Downloading also stops scanning additional
Coppermine albums or attempting alternative image URLs after HTTP 403/429,
preventing an access-denied response from producing a retry storm.
Logs include limited response diagnostics
such as Retry-After or CF-Mitigated, when provided, without including cookies
or challenge-response content.

**Polite request pacing** remains optional for other gallery adapters and is
off by default. When enabled, Copperminer
spaces outgoing gallery-discovery requests and downloads on a **per-host** basis,
including IMDb GraphQL pagination. Requests to independent hosts are scheduled
independently. Downloads retain baseline per-host spacing even when the option is off:
0.35 seconds between image request starts and 4 seconds after video/GIF starts.
With the option enabled, discovery and image requests use at least 0.7 seconds
plus up to 0.3 seconds of jitter; video/GIF requests retain their higher minimum.
Concurrent workers cannot reserve the same request-start slot. Redirected requests are paced at their destination hosts.

HTTP 429 and transient server errors trigger an adaptive cooldown. Valid
`Retry-After` values (seconds or HTTP dates) are respected. The scheduler does
not change browser fingerprints, bypass authentication/CAPTCHAs, or guarantee
that a site's scraping restrictions will allow automated access. Lower worker
counts reduce concurrent transfers; pacing controls **request starts**, not how
many transfers remain open. The toggle is captured when each discovery or download job starts, so concurrent jobs cannot alter one another's pacing mode.

### Instagram

Paste an Instagram profile, post, Reel, TV, story or highlight link. Mobile
links, user-prefixed post links and share links that redirect to a supported
Instagram page are accepted. A direct HTTPS media link on a supported Instagram
or Facebook CDN downloads that representation only. A direct link cannot
recover an expired signature or identify a higher-quality alternative.

1. Choose a session in the Instagram row. **Public** uses unauthenticated HTTP
   requests. Instagram can return the initial profile page but reject older-post
   pagination or require sign-in. Use **Browser capture** for signed-in Chrome
   acquisition, including stories, highlights, tagged posts and the separate
   Reels feed. If public pagination stops, resolve any access requirements in
   Chrome, select Browser capture and discover again. Keep the same output
   folder to reuse eligible verified media. The app remembers the Browser
   capture selection after restart; account pairing and automatic navigation
   still require consent. Other session choices are not remembered.
2. Select **Discover Galleries**. Public profile discovery offers Posts and
   Profile Pictures; authenticated discovery also lists the separate Reels and
   Tagged feeds, Stories and individual highlights. Use **Select All** or select
   the albums you want.
   The Posts feed includes pinned and collaboration posts that Instagram returns.
3. Choose an output folder and start the download. Copperminer processes active
   stories first, then highlights, profile pictures and the selected feeds.
   It fetches feed pages during download. An unknown count means the collection
   has not been traversed. Use **Stop** to cancel. A request already in flight
   may take until its timeout to return.

**Existing Chrome session (recommended when Chrome cookie import or Browser login fails).**
Use the regular Chrome profile where Instagram is already signed in. Install the
included local extension once:

1. In Copperminer, select **Existing Chrome session** and click **Browser setup**.
2. Open `chrome://extensions` in regular Chrome, enable Developer mode, click
   **Load unpacked**, and select the `browser_extension` folder in the Copperminer
   installation (the setup dialog copies its path).
3. Open an Instagram tab in that Chrome profile. Click **Discover Galleries** in
   Copperminer, then open the Copperminer extension from Chrome's Extensions
   menu. Select the Instagram tab, paste the connection code from the app log,
   and click **Connect**.
4. Keep both tabs open for discovery and download. The connection is reused
   while Copperminer is running. Disconnect before switching accounts, and
   rediscover after reconnecting. If using a share link, open it in Instagram
   first and paste the destination URL.

For profile downloads, open the exact target Instagram profile in the selected
tab before connecting. Copperminer first reads recognized profile metadata
already present in that document. For a private profile this requires positive
evidence of access from the document, or that it is your own profile. If the
document does not contain matching metadata, Copperminer can try the profile API;
it does not use the legacy search fallback in this mode. A rejected request
does not establish that the account is signed out.

The extension identifies the signed-in account from matching viewer metadata in
the loaded Instagram document and its account identifier. It does not call the
legacy account-validation API. If the identity cannot be established, the job
stops. The extension runs only the supported read-only metadata requests in the
selected Instagram document; Instagram must still authorize each request.
Session credentials stay inside Chrome; the app receives metadata
over an authenticated, loopback-only connection. No account password, cookie
export, automated browser launch or additional login is required. CDN media
transfers continue through Copperminer. Instagram can still reject or rate-limit
requests; the job stops on sign-in or verification errors. If the tab is reloaded
or closed, reconnect. Use the extension only from the Copperminer distribution;
do not share the temporary connection code. The extension is not published in
the Chrome Web Store.

**Other sessions.** Browser login opens an installed Chrome or Edge with a separate
profile under the current user's local application data folder
(`Copperminer/instagram-browser`). Complete sign-in, two-factor authentication
and verification in the browser. The browser manages its session on disk.
Remove that dedicated profile with the browser closed to forget the account.

Firefox, Chrome and Edge also support importing cookies from the local browser
when the OS permits. Profile locks and Windows browser encryption can prevent
import. In that case use Browser login or **Choose cookie file** with a Netscape
export for one account. Keep exports private and outside the archive. Copperminer
does not save a copy of imported cookies or their source path in settings.
Change the source or file and discover again to switch accounts. Use only
accounts with permission to view the content. Resolve login or checkpoint
errors in the browser before retrying. Respect rate-limit instructions.

**Organization and updates.** Files go under
`Instagram/username_ID/collection/postID_position_mediaID.ext`. Highlight
folders include the collection ID. The first folder name stays stable across
renames. Direct links use a path-derived ID. The SQLite index in the Instagram
folder tracks completed files and scan boundaries. Keep it with the archive.
Duplicates use hard links where available, so editing a linked file can affect
other collections. Otherwise Copperminer copies the file locally. It never
prunes deleted posts. Optional **JSON sidecars** contain selected post metadata
and can contain private text.

Each profile download refreshes the account and checks its numeric ID before
reading the first page. Run **Discover Galleries** again to update the highlight
list or retry incomplete highlight discovery. A collection-specific failure
leaves other albums selectable. An account challenge or rate limit stops the
job and requires fresh discovery after the restriction clears.

Quick scan stops the Posts feed after matching a sequence of 12 previously
indexed entries in order. It excludes explicitly marked pins. Older edits,
backdated additions and reordered posts can escape this shortcut. Clear
**Quick scan** for a full traversal. Stories, highlights, Reels and tagged
collections are scanned afresh. An interrupted scan discards the Posts shortcut.
Run discovery again to restart pagination and reuse completed transfers.
File reuse checks identity and size. It does not detect same-size corruption.
Instagram jobs run sequentially within one process. Do not run multiple copies
against the same destination.

**Quality.** Copperminer ranks available candidates using preview flags,
explicit HDR signals, dimensions and frame rate. Bitrate breaks ties within
a known codec family. When metadata
is missing, Instagram's ordering can determine the result. The selected
image bytes retain embedded profiles, metadata and gain maps. SDR viewers
may show only the base image. Instagram can supply a transformed or SDR-only
version. Neither original upload quality nor HDR availability is guaranteed.

The index stores measured image dimensions and video track characteristics.
Copperminer uses ffprobe on PATH or the included PyAV library to inspect video
dimensions, codec, frame rate and HDR transfer signaling. Missing measurements
remain unknown. Incomplete video records are rechecked when reused. Existing
media is replaced only when verified characteristics justify the change.
Incomparable representations and lower-resolution versions needed to recover
audio are retained as additional files with a stable `_variant_` suffix.
Minimum image dimensions also apply when reusing files across albums. Changing
the filter leaves existing files in place. Quick scan reuses an intact video
fallback for an unchanged candidate selection; a changed selection or full
scan retries the preferred representation.

Separate full-file DASH tracks require FFmpeg. Windows setup includes
`imageio-ffmpeg` as a fallback. On other platforms install FFmpeg on PATH.
Copperminer checks for embedded audio before fetching a separate track.
The muxer copies streams without re-encoding. An independent progressive MP4
can still be used when the manifest is unsupported. Protected, multi-period and
segmented-only streams are unsupported. Instagram can change its web interfaces
or withhold entries. An incomplete collection is reported in the log. A
successful traversal describes only the entries the current session received.

### AvPGalaxy galleries

Paste an individual AvPGalaxy gallery URL, such as
`https://www.avpgalaxy.net/alien-movies/prometheus/gallery/behind-the-scenes/`,
or a movie gallery index ending in `/gallery/`. Choose **Discover Galleries**,
select the desired albums, then start the download.

The adapter follows explicit same-album pagination links and reads direct
image links and explicit full-size image attributes in the gallery content.
It excludes known thumbnail paths and resized derivatives, deduplicates
image URLs, and uses the existing download queue, Referer handling,
minimum-resolution filter, and stop controls. It does not crawl unrelated
movie galleries or request a detail page or HEAD probe for every image.
An album without extractable original links reports an error instead of
being treated as an empty successful scan.

**Browser session (enabled by default for AvPGalaxy):** Copperminer opens a
visible Chrome or Edge window with a dedicated local browser profile.
If verification is presented, complete it yourself in that window. Select
any number of albums and start downloading; one browser session visits their
album pages, follows pagination, and retrieves the original images. No
per-album HTML saves are required. The dedicated profile is reused between
discovery and download, although the site may request verification again.
The first use may prompt to install Playwright into the application's Python
environment. Browser downloads are sequential, with at least one second
between request starts; images are validated and saved atomically, and existing
files are skipped. The browser does not automate verification, disguise itself,
or guarantee that access will be granted. A denied media request stops the job.

**Manual fallback:** Disable **Use browser session** to use direct HTTP
requests or imported HTML. If metadata returns HTTP 403 or 429, Copperminer
stops direct metadata requests rather than retrying the challenge. To import
a browser-accessible gallery:

1. Open the required gallery page in your regular browser and complete any
   verification presented by the site.
2. Save the actual gallery page using **Save as → Webpage, HTML Only**.
   Do not save the verification page, MHTML, or a complete webpage bundle.
3. Put the exact source page URL in **Gallery Root URL**, then click
   **AvPGalaxy HTML** and select the saved file.
4. For a movie gallery index, import the desired album pages too. For albums
   with pagination, repeat the import for every missing page URL reported
   by Copperminer, then return to the original album or index URL.

Imported pages are stored locally by page URL and shared across gallery
roots. When the root has an imported snapshot, discovery and album metadata
extraction use saved HTML only, including during a forced scan. Missing
pages are reported by URL, not silently counted as zero images. Reimport a
page to update its snapshot, or use **Forget saved HTML** for that exact URL
to remove it. Only metadata is imported; downloaded media is unaffected.

In manual fallback mode, media files are still retrieved by the normal HTTP downloader. If the site
also denies image requests, Copperminer stops the queue. Browser HTML import
does not bypass site access restrictions, transfer browser cookies, or
guarantee access to originals. JavaScript-only galleries, locally rewritten
links, and unrecognized markup may prevent extraction.

### IMDb Usage

Paste an IMDb movie, series, episode, or person URL into **Gallery Root URL**, then click **Discover Galleries**. Select **All photos** and start the download. `/mediaindex/` gallery links work too. Discovery follows every cursor page and checks the number of unique image records against IMDb's total before offering the gallery for download. **Stop** cancels IMDb discovery between requests and during retry waits.

The tree also shows **By title** for a person gallery, with titles sorted by release year and labeled with year, title type, and IMDb ID. A movie, series, or episode gallery shows **By person**, sorted by name. Select individual albums to download those photos into separate folders, or select the grouping folder to download its albums. These are subsets of the gallery's actual photo tags; a person's tree lists titles represented in their photos, rather than their entire filmography. Person tags may include crew and other credited people as well as actors.

**All photos** remains visible at the root and includes every original exposed by the selected gallery, regardless of its tags. Group downloads use the same complete catalog, preserving any existing filters. **No title tags** or **No person tags** collects images without usable grouping tags. Missing or incorrect IMDb tags can affect categorization; Copperminer does not infer identities from image content. One image can belong to multiple albums, so group counts can overlap. Choose **All photos** alone for one complete pack; choosing it together with the grouped albums also creates separate copies in the group folders.

IMDb can expose different image sets on person and title pages. An image tagged with an actor in a movie gallery may be absent from that actor's public person gallery; IMDb documents [restrictions on displaying additional name tags](https://help.imdb.com/article/contribution/images-videos/images-guidelines/G27LPBQZA7EAZGJW). For a particular title's actor photos, use the title gallery's **By person** branch. **All photos** covers the selected gallery, and cannot guarantee every photo of a person across IMDb.

A `/mediaviewer/rm…/` link offers both **Selected photo** and the complete gallery. Select the desired album; the selected photo has its own subfolder. Photos are stored under `IMDb/<title or person> (<IMDb ID>)/` using the original CDN filenames. Existing files are skipped on repeat downloads.

Use **IMDb Filters…** to configure people, titles, gallery IDs, and image types in the GUI, then click **Apply and Discover**. Gallery URLs can also combine filters. Values within `names`, `titles`, or `types` match **any** listed value; different filter groups are combined. `allNames` and `allTitles` require **every** listed person or title. Comma-separated and repeated parameters are accepted. Legacy `refine` links are supported for person IDs, title IDs, and image types. `contentTypes` is an alias for `types`. `galleries` and `allGalleries` accept IMDb gallery IDs. Unsupported parameters produce an explicit error so the selection is never silently widened. Tracking parameters (`ref_`, `ref`) and numbered `page` parameters are ignored: downloads always traverse the full selected gallery.

| Selection | Example URL |
| --- | --- |
| Movie gallery | `https://www.imdb.com/title/tt0107290/` |
| Person gallery | `https://www.imdb.com/name/nm0000554/` |
| Series gallery | `https://www.imdb.com/title/tt0944947/mediaindex/` |
| One photo | `https://www.imdb.com/title/tt0107290/mediaviewer/rm1102560512/` |
| Sam Neill in Jurassic Park, still frames | `https://www.imdb.com/title/tt0107290/mediaindex/?names=nm0000554&types=still_frame` |
| Photos tagged with two people | `https://www.imdb.com/title/tt0107290/mediaindex/?allNames=nm0000554,nm0000156` |

Filtered selections use a separate stable subfolder. IMDb's gallery API supplies original image URLs and dimensions. Copperminer removes CDN resize/crop/quality modifiers while preserving the asset ID and file format, and downloads the resulting bytes without re-encoding or upscaling. A failed original download is reported as a failure; it does not fall back to a thumbnail. Original resolution is limited by the source image uploaded to IMDb.

**Quick scan** reuses a verified complete catalog for up to five minutes; turn it off for a fresh discovery. Blocked, restricted, malformed, changing, or incomplete gallery responses fail discovery instead of being presented as a complete gallery. This integration uses IMDb's web gallery API and requires no API key or extra dependency; access and schema availability can change.

## Limitations

- Supports Coppermine, Instagram, AvPGalaxy movie galleries, IMDb title/person photo galleries, 4chan, Yandex Images text/reverse search, and a small set of rule-based sites (initially ThePlace2 and LiveJournal photos): other galleries may fail
- IMDb support downloads the images exposed by the selected public gallery. A series gallery does not recursively enumerate separate episode galleries, and a person's gallery does not recursively enumerate every film in their filmography. Use the corresponding title/episode URLs to download those galleries. IMDb may block or restrict API access; Copperminer reports that condition explicitly.
- Yandex support depends on Yandex's public HTML and can be rate-limited or CAPTCHA-gated by Yandex. Copperminer detects CAPTCHA/block pages, retries with alternate hosts, supports explicit opt-in local browser cookie reuse, and supports saved-HTML import as a manual fallback. Some result file sizes are only available after probing.
- No thumbnails or junk: heuristically skips thumbnails and UI icons to save only the original images
- Not for commercial use: See license below

## Installation

Download the versioned `Copperminer-v<version>.zip` from [Releases](https://github.com/xmarre/Copperminer/releases), or use a repository checkout. Extract the whole ZIP before launching; `gallery_ripper.py`, `imdb_gallery.py`, and `request_pacing.py` must remain in the same folder.

1. Install Python 3.10 or newer. [Download here.](https://www.python.org/downloads/)
2. Clone or download this repository.
3. On Windows, run `setup_gallery_ripper.bat` to set up everything. Launch with `start_gallery_ripper.bat`.
   To update later, either run `update_gallery_ripper.bat` or click **Update from Git** inside the app. The in-app updater checks and installs the requirements with the running Python interpreter before restarting. Retry the update if dependency installation fails.
4. On other platforms, follow these manual steps:

   Create and activate a virtual environment:

   ```bash
   python3 -m venv .venv
   # Activate with:
   # Windows:
   .venv\Scripts\activate
   # macOS/Linux:
   source .venv/bin/activate
   ```

   Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

5. Run the application:

   On Windows, double-click `start_gallery_ripper.bat`

   On any platform:

   ```bash
   python gallery_ripper.py
   ```

## License

Creative Commons Attribution-NonCommercial 4.0 International (CC BY-NC 4.0)  
See [LICENSE](LICENSE) for details.
