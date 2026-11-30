from dataclasses import dataclass
from typing import (
    List,
    Literal,
    Dict,
    Union,
    Tuple,
    Annotated,
    Optional,
    TYPE_CHECKING,
    Callable,
    Any,
    Type,
    Iterable,
)
from sqlmodel import SQLModel

if TYPE_CHECKING:
    from hashlib import _Hash as Hash  # https://github.com/python/typeshed/issues/2928
import hashlib
from pathlib import Path, PurePath
import uuid
import random
import re
import unicodedata
import string
import json
import fastapi
import pydantic
import os
from urllib.parse import urlparse


import asyncio
import threading
import yaml
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

import concurrent.futures
import datetime
from itertools import zip_longest

import time
from sqlalchemy.exc import OperationalError
from sqlmodel.ext.asyncio.session import AsyncSession
from urllib.parse import urlsplit, urlunsplit
import sys

from ftplib import FTP, error_perm
from typing import BinaryIO

import zipfile


import __main__


def to_path(
    *args: str | Path | PurePath | List[str | Path | PurePath],
    absolute: bool = True,
    expanduser: bool = True,
) -> Path:
    """Combine path fragments into one pathlib.Path

    Args:
        * (str, Path, PurePath): Provide multiple path fragment in any reasonable format that will be combined in one Path
        absolute (bool, optional): _description_. Defaults to True.
        expanduser (bool, optional): _description_. Defaults to True.

    Returns:
        Path: _description_
    """
    result_path_fragments: List[Path] = []
    for arg in args:
        if isinstance(arg, str):
            result_path_fragments.append(Path(arg))
        elif isinstance(arg, PurePath):
            result_path_fragments.append(arg)
        elif isinstance(arg, PurePath):
            result_path_fragments.append(Path(arg))
        elif isinstance(arg, list):
            for sub_arg in arg:
                result_path_fragments.append(
                    to_path(sub_arg, expanduser=False, absolute=False)
                )
    result_path = Path.joinpath(*result_path_fragments)
    if expanduser:
        result_path = result_path.expanduser()
    if absolute:
        result_path = result_path.absolute()
    return result_path


# A query parameter of a database URL whose lowercased name contains one of these
# holds a secret (for example `password`, or libpq's `sslpassword` for the client key).
_DB_URL_SECRET_QUERY_KEY_PARTS = ("password", "passwd", "pwd", "secret")


def db_url_for_logging(db_url: str | None) -> str | None:
    """The database URL with its password masked, to write it into a log.

    The password in the user info part and every query parameter whose name
    contains `password`, `passwd`, `pwd` or `secret` are replaced by `***`. A URL
    without a password is returned unchanged.

    Returns:
        The masked URL, or None if the URL can not be parsed reliably. Then nothing
        of it may be logged, it could hold the password in a form not recognized
        here. That is also the case for a URL with more than one `@`: a password
        with an unencoded `@` is split at it, and its rest would end up in the host.
    """
    if not db_url:
        return None
    from sqlalchemy.engine import make_url

    raw_url = str(db_url)
    if raw_url.count("@") > 1:
        return None
    try:
        url = make_url(raw_url)
        secret_query_keys = [
            key
            for key in url.query
            if any(part in key.lower() for part in _DB_URL_SECRET_QUERY_KEY_PARTS)
        ]
        if url.password is None and not secret_query_keys:
            return raw_url
        if secret_query_keys:
            url = url.update_query_dict({key: "***" for key in secret_query_keys})
        return url.render_as_string(hide_password=True)
    except Exception:
        return None


def get_db_type(
    db_url: str, raise_if_unknown: Exception = None
) -> Literal["sqlite", "postgres", "sqlite-memory"] | None:
    parsed_db_url = urlparse(db_url)
    if "sqlite" in parsed_db_url.scheme:
        if ":memory:" in parsed_db_url.path:
            return "sqlite-memory"
        return "sqlite"
    if "postgres" in parsed_db_url.scheme:
        return "postgres"
    if raise_if_unknown:
        raise raise_if_unknown
    return None


def normalize_sqlite_url(db_url: str) -> str:
    """
    Normalize SQLAlchemy-style sqlite URLs:
      - sqlite:///relative -> resolves relative to __main__ dir
      - sqlite:////absolute -> absolute POSIX
      - sqlite:///C:/... -> absolute Windows
    Preserves query and fragment. Leaves :memory: untouched.
    """
    parts = urlsplit(db_url)
    scheme = parts.scheme or ""
    if not scheme.lower().startswith("sqlite"):
        return db_url

    # Preserve query/fragment
    query, fragment = parts.query, parts.fragment

    # Determine raw tail after ":" up to ? or #
    after_colon = db_url.split(":", 1)[1]
    # cut off query/fragment from after_colon
    for sep in ("?", "#"):
        idx = after_colon.find(sep)
        if idx != -1:
            after_colon = after_colon[:idx]
    # count leading slashes
    leading_slashes = len(after_colon) - len(after_colon.lstrip("/"))
    fs_part = after_colon.lstrip(
        "/"
    )  # filesystem-like portion (may be '', './x', 'C:/x', 'opt/x')

    # special-case :memory:
    if fs_part == ":memory:":
        return db_url

    # If fs_part is empty, nothing to do
    if not fs_part:
        return db_url

    # Decide relative vs absolute strictly per SQLAlchemy
    is_relative = False
    is_absolute = False

    # Windows drive detection (e.g., 'C:/path' or 'C:\\path' represented as C:/ in URL)
    def is_windows_drive(s: str) -> bool:
        return len(s) >= 2 and s[1] == ":" and s[0].isalpha()

    if leading_slashes == 3:
        # sqlite:/// -> relative unless it's a windows absolute like C:/...
        if is_windows_drive(fs_part):
            is_absolute = True
        else:
            is_relative = True
    elif leading_slashes >= 4:
        # sqlite://// -> absolute POSIX
        is_absolute = True
    else:
        # Unexpected forms (e.g. fewer slashes) -> leave unchanged
        return db_url

    # Resolve accordingly
    if is_relative:
        # resolve relative to __main__ directory
        try:
            main_file = Path(
                getattr(__main__, "__file__", sys.argv[0] or ".")
            ).resolve()
        except Exception:
            main_file = Path(sys.argv[0] or ".").resolve()
        base_dir = main_file.parent
        resolved = (base_dir / fs_part).resolve()
    else:
        # absolute: Windows drive or POSIX
        if is_windows_drive(fs_part):
            resolved = Path(fs_part).resolve()
        else:
            # fs_part is like 'opt/local.db' for sqlite:////opt/local.db -> want '/opt/local.db'
            resolved = Path("/" + fs_part).resolve()

    # Rebuild SQLAlchemy-style path: three leading slashes + posix path
    new_path = f"/{resolved.as_posix()}"
    return urlunsplit((scheme, "", new_path, query, fragment))


def prepare_sqlite_parent_path_if_needed(db_url: str) -> Path | None:
    """
    Checks if the given SQL connection URL points to a SQLite file.
    If so, creates any missing parent directories for the file path and returns the path

    Parameters:
        db_url (str): The SQL database connection URL.

    Returns:
        Path | None: Path instance if it was a SQLite file and directories were ensured/created,
              None if not a SQLite file.
    """
    parsed_db_url = urlparse(db_url)

    # SQLite URLs typically look like: sqlite:///path/to/db.sqlite3
    if get_db_type(db_url) != "sqlite":
        return None
    # remove sqlite style leading "/" (see https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#connect-strings)
    db_path_clean = parsed_db_url.path[1:]
    full_db_path = Path(db_path_clean).resolve()
    full_db_path.parent.mkdir(exist_ok=True, parents=True)
    return full_db_path


def get_random_string(
    length: int = 32,
    allowed_char_sets: List[str] = [string.ascii_lowercase, string.digits],
) -> str:
    letters = "".join(allowed_char_sets)
    return "".join(random.choice(letters) for i in range(length))


def val_means_true(s: int | str | bool) -> bool:
    if isinstance(s, bool):
        return s
    if isinstance(s, int) and s == 1:
        return True
    if s.lower() in ["true", "yes", "y", "1"]:
        return True
    return False


def humanbytes(B):
    """Return the given bytes as a human friendly KB, MB, GB, or TB string."""
    B = float(B)
    KB = float(1024)
    MB = float(KB**2)  # 1,048,576
    GB = float(KB**3)  # 1,073,741,824
    TB = float(KB**4)  # 1,099,511,627,776

    if B < KB:
        return "{0} {1}".format(B, "Bytes" if 0 == B > 1 else "Byte")
    elif KB <= B < MB:
        return "{0:.2f} KB".format(B / KB)
    elif MB <= B < GB:
        return "{0:.2f} MB".format(B / MB)
    elif GB <= B < TB:
        return "{0:.2f} GB".format(B / GB)
    elif TB <= B:
        return "{0:.2f} TB".format(B / TB)


from pathlib import Path, PurePath
import subprocess

# Location where the version file is written during Docker builds
_VERSION_FILE = Path(PurePath(__file__).parent, "__version__.py")


def _read_version_file() -> dict | None:
    """Read __version__.py if it exists. Returns dict with version and branch, or None."""
    if not _VERSION_FILE.exists():
        return None
    namespace = {}
    exec(_VERSION_FILE.read_text(), namespace)
    version = namespace.get("__version__")
    branch = namespace.get("__version_git_branch__")
    if not version:
        return None
    return {"version": version, "branch": branch}


def _get_version_from_git() -> str:
    """Derive version from git via setuptools_scm. Requires .git to be present."""
    from setuptools_scm import get_version

    return get_version(
        version_scheme="no-guess-dev",
        local_scheme="node-and-date",
    )


def _get_git_branch() -> str:
    """Get current git branch name."""
    try:
        return (
            subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(_VERSION_FILE.parent),
                    "rev-parse",
                    "--abbrev-ref",
                    "HEAD",
                ],
                stderr=subprocess.DEVNULL,
            )
            .decode()
            .strip()
        )
    except Exception:
        return "unknown"


def get_version() -> str:
    branded = _read_version_file()
    if branded:
        return branded["version"]
    return _get_version_from_git()


def get_branch() -> str:
    branded = _read_version_file()
    if branded:
        return branded["branch"] or "unknown"
    return _get_git_branch()


def write_version_file(version: str | None = None) -> Path:
    """
    Write __version__.py to base_dir.

    If `version` is explicitly provided (e.g. passed from CI via --app_version),
    use it as-is. Otherwise derive from git via setuptools_scm.
    """
    resolved_version = version if version else _get_version_from_git()
    resolved_branch = _get_git_branch()

    version_file_path = Path(PurePath(Path(__file__).parent, "__version__.py"))
    if version_file_path.exists():
        version_file_path.unlink()

    content = (
        f'__version__ = "{resolved_version}"\n'
        f'__version_git_branch__ = "{resolved_branch}"\n'
    )
    print(f"Writing version file to '{version_file_path}':\n{content}")
    version_file_path.write_text(content)
    return version_file_path


def sanitize_string(s: str, replace_space_with: str = "_") -> str:
    return "".join(
        char.lower() if char.isalpha() else "_" if char == " " else char
        for char in s
        if char.isalnum() or char == " "
    )


def http_exception_to_resp_desc(e: fastapi.HTTPException) -> Dict[int, str]:
    """Translate a fastapi.HTTPException into fastapi OpenAPI response description to be used as a additional response
    https://fastapi.tiangolo.com/advanced/additional-responses/
    """
    return {
        e.status_code: {
            "description": e.detail,
            "model": pydantic.create_model("Error", detail=(Dict[str, str], e.detail)),
        },
    }


def path_is_parent(parent_path: Path | str, child_path: Path | str) -> bool:
    # check if a path is a subpath of another.
    # e.g. "/tmp/parent" is parent of "/tmp/paren/child/file.txt"
    # kudos to: https://stackoverflow.com/a/37095733/12438690
    # Smooth out relative path names, note: if you are concerned about symbolic links, you should use os.path.realpath too
    parent_path = os.path.abspath(parent_path)
    child_path = os.path.abspath(child_path)

    # Compare the common path of the parent and child path with the common path of just the parent path. Using the commonpath method on just the parent path will regularise the path name in the same way as the comparison that deals with both paths, removing any trailing path separator
    return os.path.commonpath([parent_path]) == os.path.commonpath(
        [parent_path, child_path]
    )


async def async_enumerate(aiterable, start=0):
    index = start
    async for item in aiterable:
        yield index, item
        index += 1


class HelperUnset:
    pass


def extract_bracket_values(
    input_string: str, count: int, default=HelperUnset
) -> Tuple[str]:
    """
    Extracts a specified number of values enclosed in square brackets from a given string.

    This function searches for values within square brackets (`[...]`) in the input string and
    returns a tuple containing the specified number of extracted values. If there are fewer values
    found than the requested count, the function will either fill the remaining positions with a
    provided default value or raise a `ValueError` if no default is given.

    Parameters:
    ----------
    input_string : str
        The string from which to extract values enclosed in square brackets.
    count : int
        The number of bracketed values to extract. If fewer values are found than this count and
        no default value is provided, a `ValueError` is raised.
    default_value : any, optional
        The value to use for missing entries if the string contains fewer than the required count.
        If `None` (default), an exception is raised if the count cannot be met.

    Returns:
    -------
    tuple
        A tuple containing exactly `count` values, with missing values filled by `default_value`
        if specified.

    Raises:
    ------
    ValueError
        If `count` values cannot be found and `default_value` is not provided.

    Examples:
    --------
    >>> extract_bracket_values("PACKAGE.CSV[ID]>[PRODUCTID]", 2)
    ('ID', 'PRODUCTID')

    >>> extract_bracket_values("PACKAGE.CSV[ID]", 2, default_value=None)
    ('ID', None)

    >>> extract_bracket_values("PACKAGE.CSV[ID]", 3, default_value="UNKNOWN")
    ('ID', 'UNKNOWN', 'UNKNOWN')

    >>> extract_bracket_values("PACKAGE.CSV[ID]", 3)
    ValueError: Expected 3 values, but only found 1.
    """
    # Find all occurrences of values inside square brackets
    matches = re.findall(r"\[([^\]]+)\]", input_string)

    # Check if we have enough matches
    if len(matches) < count:
        if default != HelperUnset:
            # If not enough matches, extend with default value
            matches.extend([default] * (count - len(matches)))
        else:
            # Raise an error if there are not enough matches and no default value
            raise ValueError(f"Expected {count} values, but only found {len(matches)}.")

    # Return the first `count` values as a tuple
    return tuple(matches[:count])


class PathContentHasher:
    @classmethod
    def _md5_update_from_file(cls, filename: Union[str, Path], hash: "Hash") -> "Hash":
        assert Path(filename).is_file()
        file_size = os.path.getsize(filename)
        with open(str(filename), "rb") as f:
            if file_size < 10 * 1024 * 1024:  # 10MB threshold
                # Read the entire file at once
                hash.update(f.read())
            else:
                # Use larger chunks (1MB) for better performance
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    hash.update(chunk)
        return hash

    @classmethod
    def md5_file(cls, filename: Union[str, Path]) -> str:
        return str(cls._md5_update_from_file(filename, hashlib.md5()).hexdigest())

    @classmethod
    def _md5_update_from_dir(cls, directory: Union[str, Path], hash: "Hash") -> "Hash":
        assert Path(directory).is_dir(), f"{directory} not a directory"
        for path in sorted(Path(directory).iterdir(), key=lambda p: str(p).lower()):
            hash.update(path.name.encode())
            if path.is_file():
                hash = cls._md5_update_from_file(path, hash)
            elif path.is_dir():
                hash = cls._md5_update_from_dir(path, hash)
        return hash

    @classmethod
    def md5_dir(cls, directory: Union[str, Path]) -> str:
        return str(cls._md5_update_from_dir(directory, hashlib.md5()).hexdigest())


def run_async_sync(awaitable) -> Any:
    print(
        f"run_async_sync - RUN run_async_sync '{awaitable}' SYNC->threading.active_count():{threading.active_count()}.Todo: Remove this when solution for issue #129 not under observation anymore"
    )
    result = None
    try:
        asyncio.get_running_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as e:
            result = e.submit(asyncio.run, awaitable).result()
    except RuntimeError:
        result = asyncio.run(awaitable)
    print(
        f"AFTER ync_sync - RUN run_async_sync '{awaitable}' SYNC->threading.active_count():{threading.active_count()}"
    )
    return result


def handle_integrity_error(e: Exception, reraise_others: bool = True) -> None:
    """
    Raise HTTP 409 Conflict for unique constraint violations.
    Optionally reraise non-integrity errors as-is.
    """
    if not isinstance(e, IntegrityError):
        if reraise_others:
            raise e
        return

    msg = str(e.orig).lower()

    # Check for unique constraint patterns
    unique_patterns = [
        "unique constraint",
        "duplicate key value violates unique constraint",
    ]

    if not any(pattern in msg for pattern in unique_patterns):
        if reraise_others:
            raise e
        return

    table, field = _extract_table_and_field_name_from_db_unqiue_constraint_error(e)
    if table and field:
        detail = f"Duplicate value for field '{field}' in table '{table}'"
    elif field:
        detail = f"Duplicate value for field '{field}'"
    else:
        detail = "Duplicate value violates unique constraint"

    raise HTTPException(status_code=409, detail=detail)


def _extract_table_and_field_name_from_db_unqiue_constraint_error(
    e: IntegrityError,
) -> tuple[str | None, str | None]:
    """Extract table and column name from IntegrityError message.

    Returns:
        tuple: (table_name, column_name) or (None, None) if extraction fails
    """
    msg = str(e.orig)

    # PostgreSQL: duplicate key value violates unique constraint "studies_name_key"
    if match := re.search(r'unique constraint "([^"]+)"', msg):
        constraint = match.group(1)
        # Extract table name (prefix before first underscore)
        parts = constraint.split("_")
        if len(parts) >= 2:
            table = parts[0]
            field = constraint.replace("_key", "").split("_")[-1]
            return table, field
        return None, constraint.replace("_key", "")

    # SQLite: UNIQUE constraint failed: studies.name
    if match := re.search(r"unique constraint failed: ([\w\.]+)", msg.lower()):
        full_column = match.group(1)
        if "." in full_column:
            table, field = full_column.split(".", 1)
            return table, field
        return None, full_column

    return None, None


class Unset:
    pass


def get_value_from_first_dict_with_key(
    dict_list: List[Dict], key_name: str, default=Unset
):
    """Returns the value associated with the given key from the first dictionary in the list
    that contains the key.

    Args:
        dict_list (_type_): _description_
        key_name (_type_): _description_

    Returns:
        _type_: _description_
    """
    res = next((d[key_name] for d in dict_list if key_name in d), default)
    if res == Unset:
        raise ValueError(f"Can not find '{key_name}' in dicts")
    return res


def slugify_string(s: str, spacer_string: str = "-") -> str:
    # Normalize (decompose accents)
    s = unicodedata.normalize("NFKD", s)

    # Remove diacritics (accents, umlauts, etc.)
    s = "".join(c for c in s if not unicodedata.combining(c))

    # Convert to ASCII (drops anything still non-ASCII)
    s = s.encode("ascii", "ignore").decode("ascii")

    # Replace non-alphanumeric with spacer
    s = re.sub(r"[^a-zA-Z0-9]+", spacer_string, s)

    # Clean up
    return s.strip(spacer_string).lower()


def get_default_file_data(
    config_APP_PROVISIONING_DEFAULT_DATA_YAML_FILE, raise_error=None
) -> dict:
    import __main__

    root_path = Path(__main__.__file__).parent
    default_data_yaml_path = Path(
        PurePath(root_path, Path(config_APP_PROVISIONING_DEFAULT_DATA_YAML_FILE))
    )
    file_content: Dict = None
    with open(default_data_yaml_path) as file_obj:
        file_content = yaml.safe_load(file_obj)
    if not "items" in file_content:
        raise ValueError(
            f"Unexpected format in provisioning data file at '{default_data_yaml_path}'."
        )
    return file_content


def get_now_datetime(
    timezone: datetime.timezone = datetime.timezone.utc,
    strip_timezone_from_result: bool = True,
) -> datetime.datetime:
    """_summary_

    Args:
        timezone (datetime.timezone, optional): _description_. Defaults to datetime.timezone.utc.
        strip_timezone_from_result (bool, optional): Remove datetime information from datetime. this is needed for sqlite compatibility. Defaults to True.

    Returns:
        datetime.datetime: _description_
    """
    now = datetime.datetime.now(tz=timezone)
    if strip_timezone_from_result:
        now.replace(tzinfo=None)
    return now


async def commit_with_retry_when_sqlite_is_locked(
    session: AsyncSession, retries=3, min_wait=0.5, max_wait=2.0
):
    """
    Commit wrapper with retry logic for SQLite's "database is locked" error.
    Intended only for local development using SQLite.
    Has no effect in production environments using PostgreSQL.
    """
    for attempt in range(1, retries + 1):
        try:
            await session.commit()
            return  # success
        except OperationalError as exc:
            # Only retry when it's specifically the 'database is locked' error
            if "database is locked" not in str(exc):
                raise

            if attempt == retries:
                # Last attempt — re-raise the exception
                raise

            # Wait a random amount before retrying
            wait_time = random.uniform(min_wait, max_wait)
            time.sleep(wait_time)


def sqlmodel_apply_updates(
    existing: SQLModel, incoming: SQLModel, only_set_fields: bool = True
) -> bool:
    """
    Copy fields from `incoming` to `existing`.
    With `only_set_fields`, only fields explicitly set on `incoming` are copied.
    Otherwise fields left on their default are copied as well, which resets them on `existing`.
    Returns True if at least one field was changed, otherwise False.
    """
    changed = False

    for field, new_value in incoming.model_dump(exclude_unset=only_set_fields).items():
        old_value = getattr(existing, field)

        if new_value != old_value:
            setattr(existing, field, new_value)
            changed = True

    return changed


class FTPClient:
    @dataclass
    class RemoteObject:
        name: str
        type_: Literal["file", "dir"]

    def __init__(
        self,
        host: str,
        user: str,
        password: str | pydantic.SecretStr,
        port: int = 21,
        base_dir: str | Path | None = None,
    ):
        self.host = host
        self.user = user
        self.port = port
        self.base_dir = str(base_dir) if base_dir else None
        self.password = (
            password.get_secret_value()
            if isinstance(password, pydantic.SecretStr)
            else password
        )

    def _connect(self) -> FTP:
        ftp = FTP()

        ftp.connect(self.host, self.port)
        ftp.login(user=self.user, passwd=self.password)
        if self.base_dir:
            ftp.cwd(self.base_dir)
        return ftp

    def list_files(self, remote_dir: str | Path | None = None) -> List[RemoteObject]:
        ftp = self._connect()
        try:
            if remote_dir:
                ftp.cwd(str(remote_dir))

            try:
                return [
                    FTPClient.RemoteObject(name=obj[0], type_=obj[1]["type"])
                    for obj in list(ftp.mlsd())
                ]
            except error_perm:
                lines: list[str] = []
                ftp.retrlines("LIST", lines.append)

                result: List[FTPClient.RemoteObject] = []
                for line in lines:
                    is_dir = line.startswith("d")
                    name = line.split()[-1]
                    result.append(
                        FTPClient.RemoteObject(name, "dir" if is_dir else "file")
                    )
                return result
        finally:
            ftp.quit()

    def download_file(
        self,
        remote_path: str | Path,
        local_path: str | Path,
        callback: Callable[[bytes], None] | None = None,
    ) -> None:
        ftp = self._connect()
        try:
            with open(local_path, "wb") as f:
                ftp.retrbinary(
                    f"RETR {remote_path}", f.write if not callback else callback
                )
        finally:
            ftp.quit()

    def download_to_stream(
        self,
        remote_path: str | Path,
        stream: BinaryIO,
    ) -> None:
        ftp = self._connect()
        try:
            ftp.retrbinary(f"RETR {remote_path}", stream.write)
        finally:
            ftp.quit()

    def is_server_up(self, timeout: int = 3) -> bool:
        try:
            ftp = FTP(timeout=timeout)
            ftp.connect(self.host, self.port)
            ftp.login(self.user, self.password)
            ftp.quit()
            return True
        except Exception:
            return False


def is_version_higher(v1: str, v2: str) -> bool:
    """
    Compare two generic version strings and return True if v1 is newer than v2.

    Supports semantic versions, build numbers, and date-based versions
    (e.g. "1.2.10","v1.2.10", "somename_20250404", "2023_04_04", "20090921").
    Numeric components are compared numerically, text components
    lexicographically, ignoring separators.
    """

    def tokenize(version: str):
        # Extract numeric and alphabetic chunks, ignoring separators
        parts = re.findall(r"\d+|[a-zA-Z]+", version)
        return [int(p) if p.isdigit() else p.lower() for p in parts]

    t1 = tokenize(v1)
    t2 = tokenize(v2)

    for a, b in zip_longest(t1, t2, fillvalue=0):
        if a == b:
            continue

        # Numbers outrank strings
        if isinstance(a, int) and isinstance(b, str):
            return True
        if isinstance(a, str) and isinstance(b, int):
            return False

        return a > b

    return False  # equal versions


def highest_version(versions: Iterable[str]) -> str:
    """
    Return the highest version string from an iterable of version strings.

    Comparison is performed using is_version_higher(), supporting semantic,
    build, and date-based version formats. Raises ValueError if the iterable
    is empty.
    """
    versions = list(versions)
    if not versions:
        raise ValueError("versions must not be empty")

    highest = versions[0]
    for v in versions[1:]:
        if is_version_higher(v, highest):
            highest = v

    return highest


def unzip(
    zip_path: Union[str, Path],
    destination: Union[str, Path],
    unwrap_single_dir: bool = True,
) -> Path:
    """
    Extract a ZIP archive to a destination directory.

    Optionally return the single top-level directory if the archive
    contains exactly one directory at the first level.

    Args:
        zip_path: Path to the ZIP file.
        destination: Directory where the ZIP file should be extracted.
        unwrap_single_dir: If True and the extracted content
            contains exactly one top-level directory, return that directory's path.

    Returns:
        Path to the extracted content. If unwrap_single_dir is True
        and there is a single top-level directory, this directory path is returned;
        otherwise, the destination path.
    """
    zip_path = Path(zip_path)
    destination = Path(destination)

    destination.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zip_file:
        zip_file.extractall(destination)

        # Determine top-level entries from the archive contents
        top_level_entries = {
            Path(member).parts[0]
            for member in zip_file.namelist()
            if member and not member.endswith("/")
        }

    if unwrap_single_dir and len(top_level_entries) == 1:
        candidate = destination / next(iter(top_level_entries))
        if candidate.is_dir():
            return candidate

    return destination
