# AYAR — Product Tag Module

## Summary and verified baseline

- AYAR is a Persian RTL PWA with a Python/SQLite backend and a monolithic frontend in `public/gold.html`.
- Reuse the existing navigation, responsive rail/dock, cards, form controls, Vazirmatn typography, Persian number parsing, owner-scoped state, PDF delivery, and mobile share/download behavior.
- `settings.shop_name` already stores each shop’s name and must populate tags automatically.
- AYAR has no merchant-logo setting or storage. Add one owner-scoped logo setting; use AYAR’s official mark as a clearly disclosed fallback.
- Existing inventory items and transactions contain names, weights, purity, and percentages, but V1 will not connect tags to them. Tag inputs remain manual and ephemeral.
- Add no barcode, QR code, identifier, tag history, inventory linkage, or tag-management tables.

## V1 user flow and interface

1. Open the new main section **اتیکت**, placed among specialist destinations and visible in the desktop rail.
2. Display the automatically selected shop name/logo with a link to store settings. If no merchant logo exists, explain that the AYAR mark will be printed until one is uploaded.
3. Enter product name, weight, percentage, template, size, and copies.
4. Update the preview immediately after every field, template, or size change.
5. Generate a PDF with one tag per page and the requested number of pages.

Product names are trimmed, single-line, and limited to 40 characters. Weight is positive and rounded/displayed to three decimal places; percentage is 0–100 with up to two decimals. Product values are never persisted; only template, size, and copy preferences may be retained per device.

## UI, templates, and responsive behavior

- Use a neutral light preview board in both AYAR themes because the physical tag remains white. Display selected dimensions and clarify that the screen preview is enlarged.
- Desktop uses a full-width workbench with sticky preview and controls. Mobile uses a single, thumb-friendly vertical flow.
- Four real composition templates—not color variations—are included:
  - **امضا**: asymmetric merchant band, product field, dominant weight, percentage seal.
  - **هاله**: centered logo medallion, product line, balanced lower rule.
  - **خط**: editorial split with offset vertical rule and weight as the primary figure.
  - **میراث**: restrained frame and lower cartouche.
- Use Vazirmatn throughout. Keep all designs legible in monochrome with a 1.5 mm safe zone, at least 0.25 mm strokes, and no full-bleed dark background.
- Template geometry is normalized and shared by preview/PDF renderers as closely as practical.

## Brand, data, and API contract

- Add `gs_brand` with owner primary key, normalized PNG BLOB, dimensions, digest/version, and update timestamp. Include it in `OWNED_TABLES` for wipe/account deletion lifecycle cleanup.
- Extend shop settings with logo preview, upload/replace, and removal. Browser uploads are resized; the server still validates and normalizes through existing Pillow support.
- Expose owner-scoped branding in state and through a no-store image route; return AYAR’s official mark when no merchant logo exists.
- Generate PDFs through a CSRF-protected, subscription-gated `POST /api/gold/tag.pdf` request. No tag record is written.

## Exact physical printing

- Build `gold_tag.py` atop AYAR’s existing PDF writer, embedded Vazirmatn fonts, Persian shaping, bidi handling, and alpha-PNG support.
- Convert millimetres with `mm × 72 / 25.4`; use exact page boxes and zero PDF margins.
- Generate one PDF page per copy; open/share the PDF through the existing native viewer flow rather than browser HTML printing.
- V1 presets: **60×30 mm** standard (default) and **50×30 mm** compact. Do not add custom dimensions, A4 imposition, printer SDKs, or device integration.
- Print guidance: select matching media, **Actual Size / 100%**, zero driver margins, and disable fit-to-page. Driver scaling remains outside browser control.

## Implementation and verification

1. Add tag PDF/configuration tests, input validation, exact dimensions/page count, Persian read-back, owner isolation, and logo lifecycle coverage.
2. Add the tag rendering module and safe owner-scoped brand storage/routes.
3. Add the new navigation destination, live preview, settings controls, and responsive UI.
4. Reuse/generalize PDF blob delivery helpers while preserving receipt behavior.
5. Update module packaging/removal documentation and run existing gold/PDF/browser checks.
6. Validate real media on at least one label printer before release; measure size, clipping, Persian readability, monochrome contrast, and repeated feed behavior.

## Known limits

- A PDF can specify exact physical page dimensions but cannot override printer-driver fit/margin choices.
- Detailed/color logos may lose detail on monochrome thermal printers.
- Physical calibration is a release gate and cannot be fabricated by software tests.
