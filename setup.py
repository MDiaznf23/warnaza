from pathlib import Path
from setuptools import setup, find_packages

this_directory = Path(__file__).parent
long_description = (this_directory / "README.md").read_text(encoding="utf-8")

setup(
    name="warnaza",
    version="1.0.1",
    packages=find_packages(),
    package_data={
        "warnaza": ["templates/*.template"],
    },
    install_requires=[
        "Pillow",
        "numpy",
    ],
    entry_points={
        "console_scripts": [
            "warnaza=warnaza.warnaza:main",
        ],
    },
    author="Diaz",
    description="Pure pixel color extraction from wallpaper for Linux desktop theming",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/MDiaznf23/warnaza",
    project_urls={
        "Bug Tracker": "https://github.com/MDiaznf23/warnaza/issues",
        "Documentation": "https://github.com/MDiaznf23/warnaza#readme",
        "Source Code": "https://github.com/MDiaznf23/warnaza",
    },
    classifiers=[
        "Development Status :: 4 - Beta",
        "Intended Audience :: Developers",
        "Intended Audience :: End Users/Desktop",
        "Topic :: Desktop Environment",
        "Topic :: System :: Installation/Setup",
        "Topic :: Utilities",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "License :: OSI Approved :: MIT License",
        "Operating System :: POSIX :: Linux",
        "Environment :: Console",
    ],
    keywords=[
        "color-extraction",
        "wallpaper",
        "theming",
        "rice",
        "ricing",
        "linux",
        "desktop",
        "hyprland",
        "customization",
        "palette",
    ],
    python_requires=">=3.10",
    license="MIT",
)
