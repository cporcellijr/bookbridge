"""Stand-in for a client's download_ebook_to_path, which writes to disk instead of returning bytes."""

from pathlib import Path


def streams(*bodies):
    """Side effect that writes each body in turn (the last one repeats).

    None reports a failed download and an exception is raised.
    """
    remaining = list(bodies)

    def download(book_id, ebook_filename, output_path, **_kwargs):
        body = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(body, Exception):
            raise body
        if body is None:
            return False
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(body)
        return True

    return download
