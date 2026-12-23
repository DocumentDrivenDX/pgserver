from setuptools import setup

setup(
    setup_requires=["cffi"],
    cffi_modules=["src/pgserver/_build.py:ffibuilder"], 
)
