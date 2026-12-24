"""Bounded rendered-region selection; observations never become click instructions."""

from .ui_dom import FRAME_SELECTOR, HELPERS

BACKGROUNDS = (
    "(limit) => {"
    + HELPERS
    + r"""
    const roots=[document],selectors=[];let scanned=0;
    for(let index=0;index<roots.length;index++) {
        for(const el of roots[index].querySelectorAll('*')) {
            if(++scanned>limit) return {selectors,complete:false};
            if(el.shadowRoot) roots.push(el.shadowRoot);
            if(visible(el) && getComputedStyle(el).backgroundImage!=='none') selectors.push(cssPath(el));
        }
    }
    return {selectors,complete:true};
}"""
)


async def candidates(e, branch, page, frame):
    from .explore import LimitReached

    options = e.request.visual_capture.regions
    if options is None:
        return []
    rows, seen = [], set()

    def bound(reason):
        e.defer(branch.active["action_id"], reason)
        raise LimitReached(reason)

    async def add(locator, kind):
        count = await locator.count()
        if count > options.max_candidates_per_frame:
            bound("visual_region_count_budget")
        for index in range(count):
            element = locator.nth(index)
            # Canvas retains its original capture/identity path; nested SVGs belong to their root.
            if await element.evaluate(
                "el=>el.localName==='canvas'||(el.localName==='svg'&&!!el.ownerSVGElement)"
            ):
                continue
            selector = await element.evaluate(FRAME_SELECTOR)
            if selector in seen:
                continue
            if len(rows) >= options.max_candidates_per_frame:
                bound("visual_region_count_budget")
            seen.add(selector)
            rows.append((element, {"selector": selector, "kind": kind}))

    if options.images:
        await add(frame.locator("img"), "image")
    if options.svg:
        await add(frame.locator("svg"), "svg")
    if options.backgrounds:
        scan = await frame.evaluate(BACKGROUNDS, options.max_scan_nodes)
        if not scan["complete"]:
            bound("visual_region_scan_budget")
        for selector in scan["selectors"]:
            await add(frame.locator(selector), "background")
    for selector in options.selectors:
        await add(frame.locator(selector), "selector")
    if options.viewport and frame == page.main_frame:
        if len(rows) >= options.max_candidates_per_frame:
            bound("visual_region_count_budget")
        rows.append((None, {"selector": "[viewport]", "kind": "viewport"}))
    return rows
