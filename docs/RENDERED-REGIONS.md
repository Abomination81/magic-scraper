# Rendered image, SVG and viewport acquisition

Add `regions` inside an existing `visual_capture` policy to capture ordinary image and root SVG elements automatically:

```json
{
  "regions": {},
  "max_images": 100
}
```

Canvas capture continues through its existing path. To include CSS backgrounds, specific rendered elements, or the current page viewport:

```json
{
  "regions": {
    "images": true,
    "svg": true,
    "backgrounds": true,
    "selectors": ["#records"],
    "viewport": false,
    "max_candidates_per_frame": 40,
    "max_scan_nodes": 10000
  }
}
```

`viewport: true` preserves the composited current viewport once per observed page, associated with its main frame. It can preserve pixels from closed shadow roots without inspecting their DOM. Named selectors can select a closed-root host but do not expose its internal nodes. Automatic background scanning visits ordinary DOM and open shadow roots. Existing browser exploration supplies navigation, actions, scrolling, frames and popups. Regions never create inferred click instructions or API requests.

Crops keep byte/pixel hashes and source state/frame/target/selector evidence. A new `kind` identifies image, SVG, background, selected element or viewport observations. Canvas observations retain their original shape. Overlapping element selectors deduplicate by observed element path. Separate regions may overlap in pixels; equal PNGs share one asset while retaining their distinct observations. Nested SVG roots are captured through their outer SVG.

The original PNG and optional local OCR remain separate. OCR has model confidence and text polygons, not verified records, table columns, chart meaning or links to follow. Existing local OCR repair and immutable acquisition snapshots apply. Completed saved work remains usable without the browser or model files. Old policies omit `regions` from serialization and retain their identity; an actual a57 canvas checkpoint has been reused offline by this source.

Candidate and scan limits leave the branch pending. Raising those ceilings resumes the same policy. Image count, bytes, pixels and capture time use the existing global limits. Candidate counts include matched hidden elements and are conservative before capture. The DOM scan limit bounds processed nodes; browser selector evaluation and native allocations are not a hard memory or CPU sandbox.

These are rectangular composited crops from the current viewport. Occluding content can appear inside a crop. An `img` crop reflects its rendered size, not the full original-resolution file. Clipped/offscreen content, animations, video history, missing image responses and table reconstruction remain limitations. Viewport capture increases storage and can include unrelated visible content; use narrower regions when sufficient. No model download or paid provider is added.

A ready local OCR policy is `examples/visual-regions-local.json`, using the existing hash-verified a57 model files. Pass it to `explore --visual-capture` or use the equivalent browser-job policy in acquisition.
