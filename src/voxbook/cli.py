from importlib.metadata import version
from pathlib import Path
from typing import Literal

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from sqlalchemy import or_
from sqlmodel import Session, select

from voxbook.helpers import book_position_to_file_position, format_seconds, parse_timestamp
from voxbook.library.models import Book, BookFile, LibraryRoot
from voxbook.library.progress import book_progress, book_updated_at
from voxbook.library.repository import (
    BookMatcher,
    delete_bookmark,
    get_bookmark,
    is_purge_eligible,
    list_bookmarks,
    purge_books_matching,
)
from voxbook.library.repository import (
    remove_book as remove_book_from_library,
)
from voxbook.library.scanner import rescan_libraries, scan_library
from voxbook.playback.player_service import PlayerService
from voxbook.playback.repository import PlaybackRepository
from voxbook.storage.db import engine, get_db_path, init_db

app = typer.Typer()
console = Console()
playback_repository = PlaybackRepository()

FilterStatus = Literal["not-started", "in-progress", "finished"]
SortKey = Literal["title", "progress", "recent"]


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"voxbook {version('voxbook')}")
        raise typer.Exit()


@app.callback()
def main(
    _version: bool = typer.Option(
        False,
        "--version",
        callback=_show_version,
        is_eager=True,
        help="Show the installed version and exit.",
    ),
) -> None:
    init_db()


@app.command()
def play(book_id: int) -> None:
    """Play a book by its library ID."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

        files = session.exec(
            select(BookFile).where(BookFile.book_id == book_id).order_by(BookFile.index)
        ).all()

    if not files:
        console.print("[red]Book has no files[/red]")
        raise typer.Exit(code=1)

    console.print(f"[green]Playing:[/green] {escape(book.title)}")
    console.print(
        "[dim]space: pause/play | ←/→: seek | n/p: next/prev file | "
        "</>: speed | =: normal speed | s: status | b: bookmark | q: quit[/dim]"
    )

    player_service = PlayerService(
        log=lambda message: console.print(escape(message)),
    )
    player_service.play_book(book_id, list(files), book.title)


@app.command()
def resume() -> None:
    """Resume playback from the last saved position."""
    state = playback_repository.load_last_position()

    if state is None:
        console.print("[yellow]Nothing to resume[/yellow]")
        raise typer.Exit()

    play(state.book_id)


@app.command()
def scan(path: Path) -> None:
    """Add and scan a library directory."""
    scan_library(path)
    console.print(f"Scanned directory: {escape(str(path))}")


@app.command()
def rescan() -> None:
    """Rescan configured library directories."""
    saved_roots = rescan_libraries()

    if not saved_roots:
        console.print("[yellow]No library roots configured. Use `voxbook scan <path>`.[/yellow]")
        raise typer.Exit()

    for root in saved_roots:
        console.print(f"Rescanned directory: {escape(str(root))}")


@app.command()
def roots(
    remove: str | None = typer.Option(None, "--remove", "-r", help="Remove a library root path"),
) -> None:
    """List or remove library directories."""
    with Session(engine) as session:
        if remove is not None:
            normalized = str(Path(remove).expanduser().resolve())
            existing = session.exec(
                select(LibraryRoot).where(LibraryRoot.path == normalized)
            ).first()

            if existing is None:
                console.print("[yellow]Library root not found[/yellow]")
                raise typer.Exit(code=1)

            session.delete(existing)
            session.commit()
            console.print(f"[green]Removed library root:[/green] {escape(normalized)}")
            return

        items = session.exec(select(LibraryRoot).order_by(LibraryRoot.added_at)).all()

        if not items:
            console.print("[yellow]No library roots configured[/yellow]")
            return

        table = Table(title="Library Roots")
        table.add_column("ID", justify="right")
        table.add_column("Path")
        table.add_column("Added")

        for item in items:
            table.add_row(
                str(item.id),
                escape(item.path),
                escape(item.added_at.strftime("%Y-%m-%d %H:%M:%S")),
            )

        console.print(table)


@app.command()
def search(query: str) -> None:
    """Search books by title, author, or series."""
    pattern = f"%{query}%"

    with Session(engine) as session:
        books = session.exec(
            select(Book)
            .where(
                or_(
                    Book.title.ilike(pattern),
                    Book.author.ilike(pattern),
                    Book.series.ilike(pattern),
                )
            )
            .order_by(Book.title)
        ).all()

    if not books:
        console.print("[yellow]Nothing found[/yellow]")
        return

    for book in books:
        author = book.author or "Unknown"
        series_part = f" ({book.series})" if book.series else ""
        console.print(f"{book.id}: {escape(author)} — {escape(book.title)}{escape(series_part)}")


def _load_book_summary(session: Session, book: Book) -> dict:
    book_files = session.exec(
        select(BookFile).where(BookFile.book_id == book.id).order_by(BookFile.index)
    ).all()
    book_id = book.id
    assert book_id is not None
    state = playback_repository.load_position(book_id)
    book_status, position, total = book_progress(list(book_files), state)
    return {
        "state": state,
        "status": book_status,
        "position": position,
        "total": total,
    }


def _sort_books(books: list[Book], sort: SortKey, summaries: dict) -> None:
    if sort == "title":
        books.sort(key=lambda book: book.title)
    elif sort == "progress":
        books.sort(
            key=lambda book: (
                summaries[book.id]["position"] / summaries[book.id]["total"]
                if summaries[book.id]["total"] > 0
                else 0.0
            ),
            reverse=True,
        )
    elif sort == "recent":
        books.sort(
            key=lambda book: book_updated_at(summaries[book.id]["state"]),
            reverse=True,
        )


@app.command("list")
def list_books(
    filter_status: FilterStatus | None = typer.Option(
        None, "--filter", "-f", help="Filter by status: not-started, in-progress, finished"
    ),
    sort: SortKey = typer.Option("title", "--sort", "-s", help="Sort by: title, progress, recent"),
) -> None:
    """List books with optional filters and sorting."""
    with Session(engine) as session:
        books = list(session.exec(select(Book)).all())
        summaries = {book.id: _load_book_summary(session, book) for book in books}

        if filter_status:
            target = filter_status.replace("-", " ")
            books = [book for book in books if summaries[book.id]["status"] == target]

        _sort_books(books, sort, summaries)

        if not books:
            console.print("[yellow]Library is empty[/yellow]")
            return

        table = Table(title="Library")
        table.add_column("ID", justify="right")
        table.add_column("Title")
        table.add_column("Author")
        table.add_column("Status")
        table.add_column("Progress")
        table.add_column("Position")

        for book in books:
            summary = summaries[book.id]
            position = summary["position"]
            total = summary["total"]

            if total > 0:
                progress_text = f"{position / total * 100:.1f}%"
                position_text = f"{format_seconds(position)} / {format_seconds(total)}"
            else:
                progress_text = "-"
                position_text = "-"

            table.add_row(
                str(book.id),
                escape(book.title),
                escape(book.author or "—"),
                summary["status"],
                progress_text,
                position_text,
            )

    console.print(table)


@app.command()
def bookmarks(book_id: int) -> None:
    """List a book's saved bookmarks."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

    items = list_bookmarks(book_id)

    if not items:
        console.print("[yellow]No bookmarks[/yellow]")
        return

    console.print(f"[green]Bookmarks for:[/green] {escape(book.title)}")

    for item in items:
        console.print(f"{item.id}: file={item.file_index} | pos={format_seconds(item.position)}")


@app.command()
def goto(book_id: int, position: str) -> None:
    """Play from a timestamp in the book."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

        book_files = session.exec(
            select(BookFile).where(BookFile.book_id == book_id).order_by(BookFile.index)
        ).all()

    if not book_files:
        console.print("[red]Book has no files[/red]")
        raise typer.Exit(code=1)

    try:
        book_position = parse_timestamp(position)
    except ValueError as error:
        console.print(f"[red]Invalid position: {error}[/red]")
        raise typer.Exit(code=1) from error

    file_index, file_position = book_position_to_file_position(list(book_files), book_position)

    existing_state = playback_repository.load_position(book_id)
    saved_speed = existing_state.speed if existing_state else 1.0

    playback_repository.save_position(
        book_id=book_id,
        file_index=file_index,
        position=file_position,
        speed=saved_speed,
    )

    console.print(
        f"[green]Goto:[/green] {format_seconds(book_position)} "
        f"(file {file_index}, pos {format_seconds(file_position)})"
    )

    play(book_id)


@app.command("goto-bookmark")
def goto_bookmark_command(bookmark_id: int) -> None:
    """Play from a saved bookmark ID."""
    bookmark = get_bookmark(bookmark_id)

    if bookmark is None:
        console.print("[red]Bookmark not found[/red]")
        raise typer.Exit(code=1)

    existing_state = playback_repository.load_position(bookmark.book_id)
    saved_speed = existing_state.speed if existing_state else 1.0

    playback_repository.save_position(
        book_id=bookmark.book_id,
        file_index=bookmark.file_index,
        position=bookmark.position,
        speed=saved_speed,
    )

    console.print(
        f"[green]Moved to bookmark:[/green] "
        f"file={bookmark.file_index} | "
        f"pos={format_seconds(bookmark.position)}"
    )

    play(bookmark.book_id)


@app.command("delete-bookmark")
def delete_bookmark_command(
    bookmark_id: int,
    force: bool = typer.Option(False, "--force", "-f"),
) -> None:
    """Delete a saved bookmark by ID."""
    bookmark = get_bookmark(bookmark_id)

    if bookmark is None:
        console.print("[red]Bookmark not found[/red]")
        raise typer.Exit(code=1)

    if not force:
        confirm = typer.confirm(
            f"Delete bookmark {bookmark_id} "
            f"(file={bookmark.file_index}, pos={format_seconds(bookmark.position)})?"
        )
        if not confirm:
            console.print("[green]Cancelled[/green]")
            raise typer.Exit()

    deleted = delete_bookmark(bookmark_id)

    if deleted:
        console.print("[red]Bookmark deleted[/red]")
    else:
        console.print("[red]Bookmark not found[/red]")
        raise typer.Exit(code=1)


@app.command("book-info")
def book_info(book_id: int) -> None:
    """Show book metadata and path."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

    console.print(f"[green]Book:[/green] {escape(book.title)}")
    console.print(f"[green]Author:[/green] {escape(book.author or '—')}")
    console.print(f"[green]Series:[/green] {escape(book.series or '—')}")
    console.print(f"[green]Narrator:[/green] {escape(book.narrator or '—')}")
    console.print(f"[green]Path:[/green] {escape(book.path)}")


@app.command("set-book")
def set_book(
    book_id: int,
    author: str | None = typer.Option(None, "--author"),
    series: str | None = typer.Option(None, "--series"),
    narrator: str | None = typer.Option(None, "--narrator"),
) -> None:
    """Update a book's metadata."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

        if author is not None:
            book.author = author
        if series is not None:
            book.series = series
        if narrator is not None:
            book.narrator = narrator

        session.add(book)
        session.commit()

    console.print(f"[green]Updated book {book_id}[/green]")


@app.command("set-speed")
def set_speed(book_id: int, speed: float) -> None:
    """Set a book's playback speed."""
    if speed < 0.5 or speed > 3.0:
        console.print("[red]Speed must be between 0.5 and 3.0[/red]")
        raise typer.Exit(code=1)

    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

    state = playback_repository.load_position(book_id)

    file_index = state.file_index if state else 1
    position = state.position if state else 0.0

    playback_repository.save_position(
        book_id=book_id,
        file_index=file_index,
        position=position,
        speed=speed,
    )

    console.print(f"[green]Speed set:[/green] {speed:.1f}x")


@app.command()
def remove_book(
    book_id: int,
    force: bool = typer.Option(False, "--force", "-f"),
) -> None:
    """Remove a book and its library data."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

        book_files = session.exec(
            select(BookFile).where(BookFile.book_id == book_id)
        ).all()
        file_count = len(book_files)
        bookmark_count = len(list_bookmarks(book_id))

    if not force:
        confirm = typer.confirm(
            f"Delete book '{book.title}' "
            f"({file_count} files, {bookmark_count} bookmarks)?"
        )
        if not confirm:
            console.print("[green]Cancelled[/green]")
            raise typer.Exit()

    result = remove_book_from_library(book_id)

    if not result[0]:
        console.print("[red]Book not found[/red]")
        raise typer.Exit(code=1)

    _, removed_files, removed_bookmarks, progress_removed = result

    console.print(
        f"[red]Deleted book[/red]: {escape(book.title)} "
        f"({removed_files} files, {removed_bookmarks} bookmarks, "
        f"progress {'reset' if progress_removed else 'was empty'})"
    )


@app.command("reset-db")
def reset_db(force: bool = typer.Option(False, "--force", "-f")) -> None:
    """Delete the database and all library data."""

    db_path = get_db_path()

    if not db_path.exists():
        console.print("[yellow]Database does not exist[/yellow]")
        return

    if not force:
        confirm = typer.confirm("Are you sure you want to delete the database?")
        if not confirm:
            console.print("[green]Cancelled[/green]")
            raise typer.Exit()

    db_path.unlink()

    console.print("[red]Database deleted[/red]")


def _glob_to_like(pattern: str) -> str:
    """Translate a shell-style glob into a SQL LIKE pattern."""
    return pattern.replace("*", "%")


@app.command()
def purge(
    title_glob: str | None = typer.Option(
        None,
        "--title-glob",
        help="Glob pattern to match against book titles (case-insensitive).",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """
    Remove junk books matching the given pattern.

    Always shows a dry-run preview first and asks for confirmation unless --yes
    is used. Without --title-glob the command prints a usage hint and exits.
    """
    if title_glob is None:
        console.print(
            "[yellow]Use --title-glob <pattern> to choose which books to purge.[/yellow]\n"
            "Example: voxbook purge --title-glob 'goto*'"
        )
        raise typer.Exit()

    matcher = BookMatcher(title_ilike=_glob_to_like(title_glob))

    with Session(engine) as session:
        candidates = _load_purge_preview(session, matcher)

    if not candidates:
        console.print("[green]No matching books found.[/green]")
        raise typer.Exit()

    table = Table(title="Books to purge")
    table.add_column("ID", justify="right")
    table.add_column("Title")
    table.add_column("Author")
    table.add_column("Files", justify="right")

    for book_id, title, author, file_count in candidates:
        table.add_row(
            str(book_id),
            escape(title),
            escape(author or "—"),
            str(file_count),
        )

    console.print(table)

    if not yes:
        confirm = typer.confirm(
            f"Delete {len(candidates)} book(s) and their related data?"
        )
        if not confirm:
            console.print("[green]Cancelled[/green]")
            raise typer.Exit()

    summary = purge_books_matching(engine, [matcher])

    console.print(
        f"[red]Purged:[/red] {summary['books']} book(s), "
        f"{summary['files']} file(s), "
        f"{summary['bookmarks']} bookmark(s), "
        f"{summary['progress_states']} progress state(s)"
    )


def _load_purge_preview(
    session: Session,
    matcher: BookMatcher,
) -> list[tuple[int, str, str | None, int]]:
    """Return a preview list of (id, title, author, file_count) for matching books."""
    statement = matcher.apply(select(Book))
    books = [
        book for book in session.exec(statement).all()
        if is_purge_eligible(session, book)
    ]

    preview: list[tuple[int, str, str | None, int]] = []
    for book in books:
        assert book.id is not None
        file_count = len(
            list(session.exec(select(BookFile).where(BookFile.book_id == book.id)).all())
        )
        preview.append((book.id, book.title, book.author, file_count))
    return preview


@app.command("files")
def list_files(book_id: int) -> None:
    """List a book's audio files."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

        book_files = session.exec(
            select(BookFile).where(BookFile.book_id == book_id).order_by(BookFile.index)
        ).all()

    if not book_files:
        console.print("[yellow]Book has no files[/yellow]")
        return

    book_path = Path(book.path)

    console.print(f"[green]{escape(book.title)}[/green]")

    for book_file in book_files:
        file_path = Path(book_file.path)

        try:
            display_path = file_path.relative_to(book_path)
        except ValueError:
            display_path = file_path

        console.print(f"{book_file.index:04d}: {escape(str(display_path))}")


@app.command()
def status(book_id: int) -> None:
    """Show a book's playback position and progress."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

        book_files = session.exec(
            select(BookFile).where(BookFile.book_id == book_id).order_by(BookFile.index)
        ).all()

    if not book_files:
        console.print("[yellow]Book has no files[/yellow]")
        return

    state = playback_repository.load_position(book_id)

    console.print(f"[green]Book:[/green] {escape(book.title)}")

    book_status, book_position, total_duration = book_progress(book_files, state)

    console.print(f"[green]Status:[/green] {book_status}")

    if state is None:
        return

    console.print(f"[green]File:[/green] {state.file_index} / {len(book_files)}")

    current_file = next(
        (book_file for book_file in book_files if book_file.index == state.file_index),
        None,
    )

    console.print(
        f"[green]File position:[/green] "
        f"{format_seconds(state.position)}"
        f" / {format_seconds(current_file.duration if current_file else 0)}"
    )

    console.print(
        f"[green]Book position:[/green] "
        f"{format_seconds(book_position)}"
        f" / {format_seconds(total_duration)}"
    )

    progress = book_position / total_duration * 100 if total_duration else 0
    console.print(f"[green]Progress:[/green] {progress:.1f}%")
    console.print(f"[green]Speed:[/green] {state.speed:.1f}x")


@app.command()
def volume(
    level: float | None = typer.Argument(None, min=0.0, max=100.0),
) -> None:
    """Show or set active player volume (0–100)."""
    player_service = PlayerService()

    if level is None:
        current_volume = player_service.get_volume()

        if current_volume is None:
            console.print("[yellow]No active player[/yellow]")
            raise typer.Exit(code=1)

        console.print(f"[green]Volume:[/green] {current_volume:.0f}")
        return

    if player_service.get_volume() is None:
        console.print("[yellow]No active player[/yellow]")
        raise typer.Exit(code=1)

    player_service.set_volume(level)
    console.print(f"[green]Volume set:[/green] {level:.0f}")


@app.command("reset-progress")
def reset_progress(
    book_id: int,
    force: bool = typer.Option(False, "--force", "-f"),
) -> None:
    """Reset saved playback progress for a book."""
    with Session(engine) as session:
        book = session.get(Book, book_id)

        if book is None:
            console.print("[red]Book not found[/red]")
            raise typer.Exit(code=1)

    state = playback_repository.load_position(book_id)

    if state is None:
        console.print("[yellow]Progress already empty[/yellow]")
        return

    if not force:
        confirm = typer.confirm(f"Reset progress for '{book.title}'?")
        if not confirm:
            console.print("[green]Cancelled[/green]")
            raise typer.Exit()

    playback_repository.save_position(book_id, file_index=1, position=0.0, speed=1.0)

    console.print("[red]Progress reset[/red]")


if __name__ == "__main__":
    app()
