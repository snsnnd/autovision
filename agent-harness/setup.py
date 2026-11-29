from setuptools import find_namespace_packages, setup

setup(
    name="cli-anything-mvp",
    version="0.1.0",
    description="Safe cli-anything adapter for the existing VisionCLI MVP harness",
    packages=find_namespace_packages(include=["cli_anything.*"]),
    include_package_data=True,
    package_data={"cli_anything.mvp": ["skills/*.md"]},
    entry_points={
        "console_scripts": [
            "cli-anything-mvp=cli_anything.mvp.mvp_cli:main",
        ],
    },
)
