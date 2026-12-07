from gost_thread.base_utils.paths import PathLayout

paths = PathLayout.from_environment()
for name, value in paths.as_dict().items():
    print(f"{name} - {value}")
