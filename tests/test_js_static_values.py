"""Static request methods require scoped value evidence, not a guessed GET."""

import pytest

from magic_scraper.apis import js_candidates


def requests(source):
    return [c for c in js_candidates(source, "https://example.com") if c.kind == "api"]


@pytest.mark.parametrize(
    "source,method",
    [
        ('fetch("/data")', "GET"),
        ('fetch("/data", null)', "GET"),
        ('const options={method:"POST",body:"{\\"read\\":true}"};fetch("/data",options)', "POST"),
        ('const method="POST";const options={method:method};fetch("/data",options)', "POST"),
        (
            'const options={method:"POST"};const xhr=new XMLHttpRequest();xhr.open(options.method,"/data")',
            "POST",
        ),
        ('const options={method:"POST"};fetch("/data",{method:options["method"]})', "POST"),
        ('const options={};fetch("/data",options)', "GET"),
        ('const options={method:"POST"};(()=>{fetch("/data",options)})()', "POST"),
    ],
)
def test_static_options_and_properties_resolve(source, method):
    found = requests(source)
    assert len(found) == 1 and found[0].method == method and not found[0].unresolved
    assert found[0].url == "https://example.com/data"


@pytest.mark.parametrize(
    "source",
    [
        'fetch("/data",options)',
        'fetch("/data",getOptions())',
        'let options={method:"GET"};options={method:"POST"};fetch("/data",options)',
        'const options={method:"GET"};options.method="POST";fetch("/data",options)',
        'const options={method:"GET"};mutate(options);fetch("/data",options)',
        'const options={method:"GET"};const alias=options;alias.method="POST";fetch("/data",options)',
        'const options={method:"GET"};let alias;alias=options;alias.method="POST";fetch("/data",options)',
        'const options={method:"GET"};const holder={};holder.value=options;holder.value.method="POST";fetch("/data",options)',
        'const options={method:"GET"};const alias={wrapped:options};alias.wrapped.method="POST";fetch("/data",options)',
        'const options={method:"GET"};function get(){return options};get().method="POST";fetch("/data",options)',
        'const options={method:"GET"};delete options.method;fetch("/data",options)',
        'const options={method:"GET",...runtime};fetch("/data",options)',
        'fetch("/data",{get method(){return "POST"}})',
        'fetch("/data",{__proto__:{method:"POST"}})',
        'const options={method:"POST"};function f(options){fetch("/data",options)}',
        'const options={method:"POST"};function f({options}){fetch("/data",options)}',
        'const options={method:"POST"};function f(){fetch("/data",options);const options={method:"GET"}}',
        'const options={method:"POST"};for(const options of runtime){fetch("/data",options)}',
        'const options={method:"GET"};with(runtime){fetch("/data",options)}',
        'const options={method:"GET"};eval("options.method=\\"POST\\"");fetch("/data",options)',
    ],
)
def test_unknown_or_mutated_options_remain_unresolved(source):
    found = requests(source)
    assert len(found) == 1
    assert found[0].method == "{EXPRESSION}" and found[0].unresolved
    assert found[0].url == "https://example.com/data"


def test_shadowed_blocks_do_not_overwrite_outer_method():
    found = requests(
        'const options={method:"POST"};{const options={method:"PUT"};fetch("/inner",options)}fetch("/outer",options)'
    )
    assert [(c.url.rsplit("/", 1)[-1], c.method, c.unresolved) for c in found] == [
        ("inner", "PUT", False),
        ("outer", "POST", False),
    ]


def test_url_bindings_do_not_leak_between_functions():
    found = requests(
        'const route="/outer";function first(){const route="/inner";fetch(route)}function second(){fetch(route)}'
    )
    assert [c.url for c in found] == ["https://example.com/inner", "https://example.com/outer"]
