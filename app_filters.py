"""화면에서 같이 쓰는 표시 도우미 (B 담당)"""


def size_text(b) -> str:
    """바이트 → "164.7 MB" / "1 GB" / "1.25 GB" """
    b = b or 0
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.2f}".rstrip("0").rstrip(".") + " GB"
    return f"{b / 1024 / 1024:.1f} MB"
