"""Read single-frame chest radiographs from loose files and DICOM media ZIPs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from .geometry import measurement_scale
from .project import DEFAULT_PROJECT_NAME


def _hash_stream(stream, destination=None):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
        if destination is not None:
            destination.write(block)
    return digest.hexdigest()


def file_sha256(path):
    with open(path, "rb") as stream:
        return _hash_stream(stream)


@contextmanager
def open_source(case):
    if "archive_member" in case:
        with ZipFile(case["file_path"]) as archive, archive.open(case["archive_member"]) as stream:
            yield stream
    else:
        with open(case["file_path"], "rb") as stream:
            yield stream


@contextmanager
def verified_dicom_path(case):
    """Slicer needs a filesystem path while loading. Materialize only the current member."""
    if "archive_member" not in case:
        if file_sha256(case["file_path"]) != case["source_sha256"]:
            raise ValueError("原始图像内容已变化，请重新核对数据。")
        yield case["file_path"]
        return
    with TemporaryDirectory(prefix="pneumo-dicom-") as directory:
        # Never use an archive entry name as a local write path.
        path = Path(directory) / "image.dcm"
        with open_source(case) as stream, path.open("xb") as out:
            digest = _hash_stream(stream, out)
        if digest != case["source_sha256"]:
            raise ValueError("原始图像内容已变化，请重新核对数据。")
        yield str(path)


def _ignored(name):
    return name in ("__MACOSX", DEFAULT_PROJECT_NAME) or name.startswith("._")


def _image_candidate(path):
    return not _ignored(path.name) and path.suffix.lower() in ("", ".dcm", ".dicom")


def _read_image(stream, source, path):
    import pydicom

    try:
        ds = pydicom.dcmread(stream, stop_before_pixels=True)
    except pydicom.errors.InvalidDicomError:
        return None
    if str(ds.get("Modality", "")) not in ("DX", "CR") or int(ds.get("NumberOfFrames", 1)) != 1:
        return None
    if int(ds.get("SamplesPerPixel", 1)) != 1 or str(ds.get("PhotometricInterpretation", "")) not in ("MONOCHROME1", "MONOCHROME2"):
        return None
    if not all(ds.get(key) for key in ("SOPInstanceUID", "StudyInstanceUID", "SeriesInstanceUID", "Rows", "Columns")):
        return None
    sop = str(ds.SOPInstanceUID)
    stream.seek(0)
    return {
        "case_id": "CXR-" + hashlib.sha256(sop.encode()).hexdigest()[:16],
        "file_path": str(path), "source_sha256": _hash_stream(stream),
        "source_relative_path": path.relative_to(source).as_posix(),
        "sop_uid": sop, "study_uid": str(ds.StudyInstanceUID), "series_uid": str(ds.SeriesInstanceUID),
        "rows": int(ds.Rows), "columns": int(ds.Columns), "modality": str(ds.Modality),
        "measurement_scale": measurement_scale(ds),
        "orientation_known": bool(ds.get("ImageOrientationPatient")) and bool(ds.get("ViewPosition")),
    }


def _read_path(source, path):
    if path.suffix.lower() != ".zip":
        with path.open("rb") as stream:
            return [_read_image(stream, source, path)]
    cases = []
    seen = set()
    try:
        with ZipFile(path) as archive:
            for entry in archive.infolist():
                member = PurePosixPath(entry.filename)
                if entry.is_dir() or any(_ignored(p) for p in member.parts) or not _image_candidate(member):
                    continue
                if entry.filename in seen:
                    raise ValueError(f"压缩包 {path.name} 有同名文件，无法唯一定位原片。")
                seen.add(entry.filename)
                with archive.open(entry) as stream:
                    case = _read_image(stream, source, path)
                if case is not None:
                    case["archive_member"] = entry.filename
                cases.append(case)
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError(f"无法读取压缩包 {path.name}，请检查文件是否完整、是否加密，或解压后选择影像目录。") from exc
    return cases


def scan_cases(source):
    """Index by instance UID and content, preferring a loose copy to an archived copy."""
    source = Path(source).expanduser().resolve()
    if not source.is_dir():
        raise ValueError("请选择存在的 DICOM 目录。")
    if any(part == "__MACOSX" or part.startswith("._") for part in source.parts):
        raise ValueError("这是 Mac 压缩包的辅助目录，请选择存放胸片的目录。")
    paths = []
    for directory, subdirectories, filenames in os.walk(source):
        subdirectories[:] = [name for name in subdirectories if not _ignored(name)]
        for name in filenames:
            path = Path(directory) / name
            if not _ignored(name) and (_image_candidate(path) or path.suffix.lower() == ".zip") and path.is_file():
                paths.append(path)

    unique = {}
    examined = 0
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        for cases in pool.map(lambda path: _read_path(source, path), sorted(paths)):
            examined += len(cases)
            for case in cases:
                if case is None:
                    continue
                previous = unique.get(case["case_id"])
                if previous and previous["source_sha256"] != case["source_sha256"]:
                    raise ValueError("发现相同图像标识但内容不同的文件，已停止导入，请先核对来源。")
                if previous is None or "archive_member" not in case:
                    unique[case["case_id"]] = case
    if not unique:
        raise ValueError("没有找到可用的单帧 CR/DX 灰度 DICOM 图像。支持 .dcm、.dicom、无扩展名文件及 ZIP 中的影像。")
    return sorted(unique.values(), key=lambda c: c["case_id"]), examined - len(unique)
