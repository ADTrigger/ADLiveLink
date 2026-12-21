def is_extension() -> bool:
    return bool(__package__) and __package__.startswith("bl_ext.")


__addon_name__ = ".".join(__package__.split(".")[:3]) if is_extension() else __package__.split(".")[0]

CONTROL_HOST = "127.0.0.1"
CONTROL_PORT = 8765
SHARED_MEMORY_TOTAL_SIZE = 64 * 1024 * 1024
SHARED_MEMORY_MIN_MB = 16
SHARED_MEMORY_MAX_MB = 1024
SHARED_MEMORY_DEFAULT_MB = SHARED_MEMORY_TOTAL_SIZE // (1024 * 1024)
