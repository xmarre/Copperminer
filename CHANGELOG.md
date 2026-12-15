# Changelog

## Unreleased

- Keep the dedicated automatic capture renderer active using a debugger-session setting without selecting its tab or requiring a visible window. Dispatch automatic page operations through the tab owner and release the debugger on worker takeover or disconnect. Report renderer emulation support and actual document visibility; a stalled scan remains partial.
- Reload the unpacked Chrome extension after updating (protocol 10, extension 1.5.1).

## 0.4.19 — 2026-12-15

- Reload the unpacked Chrome extension after updating (protocol 9, extension 1.5.0).
- Add an optional separate visible capture window for profile grids that do not paginate in inactive tabs. Keep existing browsing tabs untouched and relinquish ownership if the dedicated window is repurposed.
- Run loopback transport and capture timers in the extension service worker. Retry lost local acknowledgements without repeating Instagram operations; distinguish transport timeouts from account and access failures.
- Resume an existing captured download after a local connection interruption by explicitly reconnecting with the same account and automatic navigation consent.
- Report document visibility, rendered tiles, actual scroll movement, attempted writes, scroll range and recognized pagination signals by collection. Probe nonempty scrollable grids with unknown pagination once before reporting a visible end. Use immediate scroll steps and widen a step only if a scroll container does not move, including mandatory scroll snapping.

## 0.4.18 — 2026-12-14

- Reload the unpacked Chrome extension after updating (protocol 8, extension 1.4.1).
- Track unique indexed entries by collection and report completed archive work on interruption.
- Improve scrolling of nested profile grids and retry entry into a stalled pagination boundary without selecting the background tab. Recognize additional account-bound pagination envelopes and corroborate otherwise untagged metadata against the rendered Tagged grid.
- Park debugger leases on a blank document, validate them before reuse, serialize lease release and reacquisition, distinguish unsettled metadata and debugger failures, and retain verified profile rows when the user takes over or closes the worker tab. Keep monitoring late restrictions without blocking a new document on retired-loader requests.

## 0.4.17 — 2026-12-14

- Remember the explicit Browser capture selection across application restarts without saving credentials or cookie paths. Pairing and automatic-navigation consent remain session-scoped.
- Explain the limits of unauthenticated profile pagination. Report non-JSON public pagination responses as incomplete, retain completed archive files and direct the user to signed-in Browser capture after resolving access requirements.

## 0.4.16 — 2026-12-14

- Reload the unpacked Chrome extension after updating (protocol 7, extension 1.4.0).
- Automatic Instagram capture uses a dedicated muted background tab. Keep the signed-in tab and connection page open. Leave the worker in the background.
- Overlap post detail acquisition with archive writes, reuse debugger attachments and skip eligible verified files during Quick scan. Disable Quick scan and rediscover to recheck detail-only changes.
- Report browser timings, selection changes, archive reuse and partial collection outcomes.
- Preserve the full network quiet interval after pending work completes and inspect final document metadata.
- Monitor access restrictions across reusable debugger leases, revoke worker ownership on activation, and bind archive verification to file generations.
- Wait for verified secondary collection redirects before continuing discovery. Preserve conservative cache invalidation when the offered representation changes.
- Chrome's debugger notice remains visible. First-time downloads still acquire post detail metadata. Live authenticated Instagram compatibility, original-quality availability, full historical coverage and sustained background resource consumption remain unverified.

## 0.4.15 — 2026-12-14

### Added

- Add Browser capture mode with session-scoped consent for automatic profile navigation and scrolling. Collect media metadata delivered by Instagram's web application without replaying metadata requests. Reuse the connection for subsequent profiles.
- Stream captured records through bounded batches into a temporary disk-backed index. Preserve verified partial collections and completed archive files.
- Acquire post-detail metadata during selected-album downloads to resolve incomplete carousels and obtain additional offered representations. Refresh expired media URLs by target.

### Safety and reliability

- Bind capture jobs to the account, connection and document generation. Revoke navigation on disconnect, acknowledge cancellation and release the debugger. Stop on recognized access restrictions, including application errors returned with HTTP 200.
- Track outstanding pagination requests and recognized pagination metadata. Report stalled scans and partial coverage.
- Preserve richer representation metadata and high-resolution avatar candidates. Separate ordinary stories from highlights.

### Upgrade and limitations

- Reload the unpacked Copperminer extension in Chrome after upgrading (browser protocol 6, extension 1.3.0). Select Browser capture and enable automatic navigation when pairing. Keep the selected Instagram tab and extension connection tab open. Opening stories can mark them as viewed.
- Live Instagram response compatibility, full historical coverage and original-quality/HDR availability remain unverified. Stories and highlights not linked by the profile may require their own URLs. The temporary discovery index does not persist across application restarts; completed archive files do.
- Chromium integration tests use controlled responses and cover navigation, pagination, cancellation, connection reuse, detail enrichment, targeted expiry recovery and bounded queue backpressure.

## 0.4.14 — 2026-12-13

### Fixed

- Read matching profile metadata from the selected Instagram document in Existing Chrome session mode. Require evidence of access for private profiles and preserve available profile picture variants.
- Remove the obsolete search fallback from the browser transport. Report the profile API failure directly when document metadata is unavailable.

### Validation and limitations

- Open the exact target profile in regular Chrome before pairing. Reload the unpacked Copperminer extension after updating; browser protocol 3 is required.
- Chromium integration tests cover discovery, profile revalidation, an image download with controlled responses, and private-profile permission checks. Live profile, feed, story and highlight availability remains unverified. Instagram access restrictions and rate limits still apply.

## 0.4.13 — 2026-12-13

### Fixed

- Identify the signed-in viewer from corroborated account metadata in the loaded Instagram document instead of requiring the legacy account-validation endpoint. Stop on missing or conflicting identity and on rejected metadata requests.
- Report the failed Instagram browser operation and observed HTTP status without logging request parameters or response contents. Distinguish an opaque redirect from an actual HTTP 401, and report browser transport failures separately from authentication requirements.
- Detect incompatible installed browser extension versions during pairing and provide an explicit reload instruction.

### Validation and limitations

- Reload the unpacked Copperminer extension in Chrome after updating. The new browser protocol is incompatible with the previous extension.
- The document identity path and subsequent metadata requests are covered by Chromium integration tests with controlled responses. Live authenticated Instagram metadata availability remains unverified. Service-side access restrictions and rate limits still apply.

## 0.4.12 — 2026-12-13

### Added

- Connect a signed-in Instagram tab in regular Chrome through the included local extension. Metadata requests run in the selected tab without exporting session cookies, decrypting browser databases or launching a separate sign-in browser.
- Pair the extension with Copperminer using a temporary local connection code. Reuse the connection between discovery and download while both browser tabs remain open.

### Improved

- Recommend Existing Chrome session when browser cookie import fails. Provide extension installation instructions through Browser setup.
- Retain request pacing, account validation, cancellation and intervention handling for the browser transport.

### Validation and limitations

- Linux and Windows regression tests include the actual extension running in Chromium against controlled Instagram responses. Live authenticated Instagram behavior remains unverified.
- Install the unpacked extension from the included browser_extension folder. Keep the selected Instagram tab and connection page open. Resolve share links in the browser before pasting their destination URL. Instagram access restrictions and rate limits still apply.

## 0.4.11 — 2026-12-13

### Added

- Archive accessible Instagram profiles, individual posts, mixed-media carousels, Reels, active stories, highlights, tagged posts and profile pictures through the gallery tree.
- Use public access for exposed posts and profile pictures, or sign in through a dedicated Chrome or Edge profile, browser cookie import or a Netscape cookie file. Authenticated discovery exposes the additional collections.
- Prioritize active stories, refresh expired media links and reuse indexed media across collections. Optional JSON sidecars retain selected post metadata.
- Preserve image bytes, embedded color profiles and HDR gain maps. Combine separate video and audio tracks by FFmpeg stream copy. Inspect downloaded video with ffprobe or PyAV and preserve useful alternative representations without overwriting higher-quality files.

### Improved

- Refresh profile identity and pagination state before downloads. Quick Scan can reuse an existing post-history boundary and intact video fallbacks; full scans retry historical content and preferred representations.
- Apply minimum image dimensions to reused media, preserve available audio and stop on authentication challenges or rate limits until rediscovery.
- Install updated dependencies through the in-app Git updater before restarting. Windows setup includes an FFmpeg fallback.

### Validation and limitations

- Public post, carousel and Reel downloads were exercised live. Linux and Windows regression coverage includes session handling, archive reuse, HDR gain-map preservation and HDR video stream copying.
- Complete live profile pagination, authenticated downloads, live stories and highlights, and Instagram HDR acquisition remain unverified. Availability depends on Instagram and account permissions. Quick Scan can miss historical changes; use a full scan for backfills. Protected or segmented-only DASH is unsupported.

## 0.4.10 — 2026-12-01

### Added

- Use a visible Chrome or Edge browser session by default for AvPGalaxy discovery and downloads. Traverse selected subgalleries and pagination without manual HTML exports, and reuse a dedicated local browser profile between jobs.
- Retrieve original image bytes through the browser, validate image content and dimensions, skip existing files and publish completed files atomically. Prompt for Playwright installation if required.
- Retain manual HTML import as a fallback. Site verification remains manual; denied requests stop the browser job. Live AvPGalaxy access and gallery completeness are not guaranteed.

## 0.4.9 — 2026-12-01

### Added

- Import browser-saved AvPGalaxy gallery HTML when automated metadata requests are denied. Retain per-page snapshots across discovery and download preparation, including offline pagination.
- Report the exact missing page URL and reject verification pages or unsupported saved markup. Allow individual imported snapshots to be removed.

### Fixed

- Stop further AvPGalaxy media requests after HTTP 403 or 429 to avoid repeated requests to a restricted host.

### Limitations

- Browser HTML import does not transfer browser authentication or guarantee media access. Actual gallery markup and media retrieval remain unverified where the site denies automated requests.

## 0.4.8 — 2026-12-01

### Added

- Discover AvPGalaxy movie gallery indexes and individual albums, following explicit album pagination and extracting direct full-size image links without per-image page requests.
- Reuse the existing download queue, caching, minimum-resolution filtering and cancellation controls. Deduplicate original links, exclude known thumbnail derivatives, and handle colliding filenames.

### Validation and limitations

- Synthetic regression fixtures cover album discovery, pagination, image selection, filename handling and download integration. Live compatibility and completeness remain unverified where AvPGalaxy denies automated access or uses unrecognized markup.

## 0.4.7 — 2026-11-17

### Added

- Download directly linked HTTPS media files from live 4chan post comments and available archived-thread comments, including Catbox video links.
- Deduplicate repeated links, avoid filename collisions, reject non-file URLs and unsafe redirects, and validate response content before saving linked media.
- Count linked files during discovery, retain the existing thread-folder layout and support re-runs without redownloading existing files.

## 0.4.6 — 2026-11-13

### Improved

- Pre-filter undersized Coppermine photos using explicitly labeled **original dimensions** in existing album thumbnail markup. No image transfer or display-page fetch is required when metadata proves an image fails either minimum. Do not infer original size from thumbnail HTML width/height.
- Re-apply configurable thresholds to unfiltered cached album entries; changing a threshold does not require redownloading or invalidate valid image candidates. Raise the album image-extractor cache version to retain original dimension metadata.
- Inspect image dimensions incrementally in the first streamed bytes of JPEG/PNG/WebP and other Pillow-supported formats, closing the download before the full body arrives when the header proves a file undersized. Retain post-download verification for formats with delayed headers and for nonstandard responses.
- Deduplicate URL candidates differing only in URL-encoded versus literal spaces, avoid generated thumbnail downloads under a resolution filter, and skip redundant display-page probes when the original Coppermine image has already failed the size requirement.
- Retain normal download behavior when filtering is disabled; continue checking distinct high-resolution candidates when the original is missing or otherwise unavailable.

### Validation

- Targeted regression tests for tooltip-based prefiltering, cache re-evaluation, unknown metadata, per-image association, early streaming termination, equivalent URLs, original-missing fallback, and complete large-image downloads.
- Browser rendering and behavior on sites without usable thumbnail metadata require live validation. Early header termination reduces transferred bytes but cannot remove the initial HTTP request when the source page does not expose original dimensions.

## 0.4.5 — 2026-11-13

### Fixed

- Coppermine category links to previously explored ancestors or siblings are treated as navigation, not unavailable child categories. Circular breadcrumbs no longer create spurious `[incomplete]` placeholders or a false incomplete-discovery message.
- Reused quick-scan subtrees register their descendants as visited, preventing later navigation links from duplicating those categories.
- Invalidate the prior category-tree cache version to clear incorrectly persisted breadcrumb placeholders while preserving cached page HTML and image metadata.
- Preserve incomplete markers for actual inaccessible category pages, including HTTP failures, instead of suppressing genuine partial scans.

### Validation

- Regression tests cover the ancestor-breadcrumb hierarchy, previously visited siblings, cached descendant reuse, legacy cache invalidation, and genuine fetch failures.
- No live requests to third-party gallery servers are needed for the fix. Runtime site-specific behavior and Windows GUI display remain unverified until exercised on an affected gallery.

## 0.4.4 — 2026-11-12

### Fixed

- Distinguish an expired 4chan thread (HTTP 404/410) from a successful thread with no attachments. Expired live-thread URLs now initiate archive recovery instead of presenting a misleading completed empty album.
- Fetch each live thread's API JSON once for both its subject and media metadata. Live access errors other than 404/410 propagate instead of being suppressed.
- Automatically try the archived.moe FoolFuuka thread API, followed by TheBArchive's /b/ API when needed. Missing or blocked archive metadata surfaces as an explicit failure rather than a fabricated zero-image result.
- Preserve a validated archive metadata snapshot from discovery through the download step; do not request the same archive API again when the user starts downloading an expired thread.
- Accept live 4chan thread URLs in the archive JSON browser import and archive API helper buttons. Accept direct /b/ links from TheBArchive while retaining the existing 4chan folder-matching and original-media verification behavior.
- Clarify when a server-side block prevents archive recovery and expose the alternative /b/ API for browser-assisted imports.
- Resolve relative media links against the successful archive provider, including imported TheBArchive browser JSON, and preserve the resolved URLs in the in-memory snapshot.
- Enforce 4chan's documented minimum one-second spacing between requests to the official metadata API and prevent those requests from inheriting a LiveJournal Referer header. Add regression tests for provider-relative original URLs and missing redirect metadata.

### Validation and limitations

- Regression coverage checks one-fetch live discovery, expired-thread fallback, alternate archive response handling, snapshot reuse across discovery/download, URL routing and archive imports.
- A live HTTP 404/410 does not establish that the thread is archived. Third-party metadata and original-media availability are independent. HTTP 403 access restrictions and Cloudflare challenges cannot be bypassed by this change. Real-site archive access and Windows GUI behavior require independent testing.

## 0.4.3 — 2026-11-12

### Fixed

- Coppermine galleries now receive proactive per-host pacing of at least 3 seconds between page and media requests, regardless of the generic optional pacing control. Coppermine downloads run with one worker to avoid parallel fetch bursts.
- Category discovery no longer opens each album merely to calculate its image count. Read counts from category listings or prior cache; show unknown counts until the album is opened.
- Cached HTML revalidation uses one conditional GET instead of HEAD followed by GET. Unchanged pages retain their extracted image-list and album metadata, avoiding unnecessary follow-on fetches.
- HTTP 403/429 during cached-page revalidation propagates to the existing incomplete-discovery handling rather than being silently treated as a successful cached page.
- Coppermine discovery honors the Stop flag before each request and during host pacing/retry waits. Cancellation is not mistaken for an incomplete or successfully cached scan.
- Blocked album pagination and image downloads stop further Coppermine requests instead of continuing through additional albums or retrying image variants.

### Diagnostics and validation

- Access-denied discovery logs report a limited allowlist of server-provided response headers (when present), without logging cookies or response bodies.
- Mocked gallery and request-scheduler regression tests verify reduced request counts, retained caches, pacing before any error, host isolation, and access-denial behavior.

### Limitations

These safeguards reduce request load and the risk of automated access restrictions; they cannot guarantee access to hosts that independently reject scraper traffic. Existing server-side blocks are not bypassed or removed. Live compatibility with site-specific defenses and Windows GUI rendering require independent verification.

## 0.4.2 — 2026-11-12

### Fixed

- Coppermine discovery keeps previously crawled categories and albums when category requests fail. Unavailable category links remain as visible incomplete placeholders instead of disappearing from the tree.
- Discovery stops attempting additional pages on the blocked host after HTTP 403/429, marks partially refreshed trees as incomplete, and revisits those branches on subsequent discovery. Prior successful page-cache entries survive interrupted forced refreshes.
- A new tree-cache schema invalidates legacy trees that could incorrectly represent incomplete scans as complete.

### Added

- Opt-in image-resolution filter with configurable minimum width and height, remembered in settings. Inspect actual image dimensions before publishing downloaded files and try remaining candidates when one is too small.
- Apply resolution filtering to Coppermine, rule-based galleries, IMDb, Yandex and 4chan/archive image downloads; preserve videos and already downloaded files.
- Regression tests for access-denied recovery, cached subtree retention, incomplete-cache traversal and undersized candidate handling.

### Limitations

A blocked site does not expose missing album data; incomplete placeholders are resolved only after access returns. The filter measures pixel dimensions, not blur or compression quality. Tests use mocked server responses and sample images; live site behavior and Windows GUI usability still require verification.

## 0.4.1 — 2026-11-11

### Fixed

- Archived.moe may reject Python API requests with HTTP 403 even when the thread is viewable in a browser. Show a dedicated, actionable message and open the exact thread API URL in the user's browser on request.
- Add **Import saved thread JSON** to read a browser-saved FoolFuuka API response. Validate its thread ID, board (when present), JSON structure and input size; reject HTML challenge/error pages and mismatched threads.
- Pass the validated in-memory archive snapshot through both discovery **and** download, preventing the second API fetch that would otherwise fail with another 403.
- Keep existing folder matching, original-only candidates, size/hash verification, request pacing and file-preserving downloads unchanged.

### Limitations

Browser access to the API and successful original-media downloads still depend on archived.moe and linked services. This fallback is manual if normal API discovery is blocked; it does not bypass Cloudflare or grant access to unavailable originals. Automated tests cover the import flow; live browser export and Windows GUI behavior still require independent verification.

## 0.4.0 — 2026-11-11

### Added

- Paste an `archived.moe/<board>/thread/<id>` link to discover and recover original-media attachments from an expired 4chan thread.
- Archived threads reuse the matching live 4chan download directory by board and thread ID, even when the archive's subject differs. Existing filenames are skipped; missing files are added without replacing them.
- Retry archived original-media candidates, including linked external full-image sources and still-available 4chan CDN URLs. Validate original byte count and MD5 when available; treat unavailable originals and thumbnail/HTML responses as failures, not completed downloads.
- Focused regression coverage for archive metadata, source routing, folder matching, duplicate filenames, fallback downloads, and unavailable originals.

### Limitations

- Archived.moe archives thumbnails for many attachments; their originals may no longer exist. Candidate counts do not guarantee recoverable bytes.
- Archived.moe or linked hosts can impose Cloudflare challenges, access restrictions, or disappear. Browsing archived board indexes and live recovery automation are not included. Live compatibility and Windows GUI behavior still require real-world validation.

## 0.3.0 — 2026-10-13

### Added

- **Polite request pacing**: optional atomic per-host request-start spacing during gallery discovery and media downloads, including IMDb GraphQL and 4chan media.
- Shared adaptive cooldown on HTTP 429 and transient 5xx responses, with support for numeric and HTTP-date `Retry-After`.
- Redirected requests are paced at the destination host, not solely the initiating host.
- Cancellation-aware waits, per-job download-worker configuration, and independent pacing options for simultaneous discovery and download jobs.

### Fixed

- Parallel workers can no longer reserve the same host request-start slot.
- 4chan downloads now write temporary files and atomically finalize completed media.
- Worker failures acknowledge queue entries to prevent stalled batches.

### Limitations

Pacing spaces request starts, not simultaneous in-flight transfers, and does not bypass access restrictions or CAPTCHAs. Optional polite pacing remains off by default; baseline media pacing stays active. Site-dependent anti-bot behavior and Windows GUI rendering require independent runtime verification.

## 0.2.0 — 2026-10-13

### Added

- Actor/person photo galleries now show a **By title** tree with release years, title types, and separate downloadable albums.
- Movie, series, and episode galleries now show a **By person** tree with separate downloadable albums for tagged people.
- **All photos** remains visible at the expanded gallery root and preserves every original exposed by the selected gallery.
- **No title tags** and **No person tags** albums retain photos without usable grouping metadata. Photos with multiple tags appear in every matching group.
- Groups reuse the complete gallery catalog and preserve any existing filters. Older caches are refreshed to obtain tag metadata.
- Release notes now include only the published version's changelog entry.

### Coverage

IMDb person and title galleries can expose different photo sets, and photo tags can be absent or inaccurate. **All photos** covers the selected gallery. For a particular title's actor photos, use that title gallery's **By person** branch. Title groups list titles represented in a person's photos. Group counts can overlap, and selecting the whole gallery together with individual groups creates copies in their separate folders.

## 0.1.0 — 2026-10-13

First versioned release of Copperminer, including Coppermine, rule-based galleries, 4chan, Yandex Images, and IMDb photo galleries.

### Added

- Complete IMDb movie, series, episode, and person photo galleries, with cursor pagination and image-count validation.
- Individual IMDb media viewer photos, with a choice between the selected photo and its full gallery.
- IMDb Filters controls for combining people, titles, image types, and gallery IDs, including any/all matching.
- Original-resolution IMDb downloads without re-encoding or thumbnail fallback; complete catalogs integrate with cache and history.
- Explicit errors for blocked, restricted, changing, malformed, or incomplete IMDb galleries.
- Versioned source ZIP releases published after tests pass on `master`.

### Fixed

- Interrupted or empty downloads no longer leave a completed filename that subsequent attempts would skip.
- An unavailable IMDb selection no longer aborts downloads from other selected albums.
- Cancellation during IMDb album scraping stops the batch before creating the download queue.

### Limitations

- IMDb downloads cover the selected public gallery. Separate episode and filmography galleries require their own URLs.
- IMDb's web API availability and schema may change.
- Windows GUI rendering has not been verified for this release.
