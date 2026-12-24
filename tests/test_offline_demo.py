import socket

from examples.offline_demo import main
from magic_scraper import keychain_results


async def test_offline_demo(tmp_path, monkeypatch, capsys):
    def reject_network(*args, **kwargs):
        raise AssertionError("The saved page must work offline")

    monkeypatch.setattr(socket, "getaddrinfo", reject_network)
    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(keychain_results, "ROOT", tmp_path / "results")
    monkeypatch.chdir(tmp_path)

    await main()
    output = capsys.readouterr().out
    await main()
    assert capsys.readouterr().out == output
    table, summary = output.strip().split("\n\n")
    assert [" ".join(row.split()) for row in table.splitlines()] == [
        "Field Value Source",
        "name Tidepool Mug open_graph",
        "sku 00427 visible",
        "price 18.50 microdata",
        "price_currency USD microdata",
        "availability InStock visible",
    ]
    assert "0 HTTP requests" in summary
