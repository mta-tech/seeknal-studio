# Seeknal app icon

Source: inline `<svg viewBox="0 0 28 28">` brand mark in the page header of
https://seeknal.exe.xyz/ (fetched 2026-11-17). The site publishes no favicon,
apple-touch-icon or web manifest (all 404), so the inline SVG is the only logo.
`seeknal-logo.svg` is that mark verbatim (transparent background, brand colours
#00CBA8 teal and #FF6430 orange). `AppIcon-master.svg` places it on the site's
dark tile (#0f1e18 to #080c0a) at 824x824 inside a 1024 canvas (macOS padding).

Regenerate `../AppIcon.icns` (macOS, no extra tools), from this directory:

    qlmanage -t -s 1024 -o /tmp/icon-out AppIcon-master.svg
    cp /tmp/icon-out/AppIcon-master.svg.png AppIcon-1024.png
    mkdir AppIcon.iconset
    for s in 16 32 128 256 512; do
      sips -z $s $s AppIcon-1024.png --out AppIcon.iconset/icon_${s}x${s}.png
      sips -z $((s*2)) $((s*2)) AppIcon-1024.png --out AppIcon.iconset/icon_${s}x${s}@2x.png
    done
    iconutil -c icns AppIcon.iconset -o ../AppIcon.icns && rm -r AppIcon.iconset

`AppIcon-1024.png` and `seeknal-logo.svg` are also the inputs for the future
Windows `.ico` (scale the PNG to 16/32/48/256 px). `make_placeholder_icon.py`
is the old procedural placeholder generator, kept for reference only; it no
longer writes `../AppIcon.icns`.
