"""The local store used by tests and local runs."""

from pathlib import Path


def test_a_message_joins_the_queue_only_once_it_is_written(store, monkeypatch):
    seen = []
    write = Path.write_text

    def check(path, text, *args, **kwargs):
        seen.append(store.receive(60))  # another worker looks at the queue just before the text is written
        path.touch()
        seen.append(store.receive(60))  # and once the file exists but is still empty
        return write(path, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", check)
    store.send("a message")
    monkeypatch.undo()
    assert seen == [None, None]
    assert store.receive(60).text == "a message"
