#!/usr/bin/env python3
import os

# Keep the jsii cache outside potentially group-writable XDG cache directories.
os.environ.setdefault('JSII_RUNTIME_PACKAGE_CACHE_ROOT', os.path.expanduser('~/.jsii-package-cache'))

import aws_cdk as cdk

from osint.osint_db import OsintDb
from osint.osint_build import OsintBuild
from osint.osint_download import OsintDownload
from osint.osint_layer import OsintLayer
from osint.osint_list import OsintList
from osint.osint_s3 import OsintS3
from osint.osint_search import OsintSearch
from osint.osint_stack import OsintStack
from osint.osint_tld import OsintTld
from osint.osint_update import OsintUpdate

app = cdk.App()

env = cdk.Environment(
    account = os.getenv('CDK_DEFAULT_ACCOUNT'),
    region = 'us-east-2'
)

synthesizer = cdk.DefaultStackSynthesizer(
    qualifier = 'lukach'
)

OsintStack(
    app, 'OsintStack',
    env = env,
    synthesizer = synthesizer
)

s3_stack = OsintS3(
    app, 'OsintS3',
    env = env,
    synthesizer = synthesizer
)

for stack_name, region in (
    ('OsintS3Use1', 'us-east-1'),
    ('OsintS3Usw2', 'us-west-2')
):
    OsintS3(
        app, stack_name,
        built_only = True,
        env = cdk.Environment(
            account = os.getenv('CDK_DEFAULT_ACCOUNT'),
            region = region
        ),
        synthesizer = synthesizer
    )

db_stack = OsintDb(
    app, 'OsintDb',
    env = env,
    synthesizer = synthesizer
)

list_stack = OsintList(
    app, 'OsintList',
    env = env,
    synthesizer = synthesizer
)
list_stack.add_stack_dependency(db_stack)

tld_stack = OsintTld(
    app, 'OsintTld',
    env = env,
    synthesizer = synthesizer
)
tld_stack.add_stack_dependency(db_stack)

layer_stack = OsintLayer(
    app, 'OsintLayer',
    env = env,
    synthesizer = synthesizer
)

OsintSearch(
    app, 'OsintSearch',
    duckdb_layer = layer_stack.duckdb,
    env = env,
    synthesizer = synthesizer
)

for stack_name, region in (
    ('OsintLayerUse1', 'us-east-1'),
    ('OsintLayerUsw2', 'us-west-2')
):
    regional_layer = OsintLayer(
        app, stack_name,
        env = cdk.Environment(
            account = os.getenv('CDK_DEFAULT_ACCOUNT'),
            region = region
        ),
        synthesizer = synthesizer
    )
    OsintSearch(
        app, stack_name.replace('Layer', 'Search'),
        duckdb_layer = regional_layer.duckdb,
        env = cdk.Environment(
            account = os.getenv('CDK_DEFAULT_ACCOUNT'),
            region = region
        ),
        synthesizer = synthesizer
    )

download_stack = OsintDownload(
    app, 'OsintDownload',
    duckdb_layer = layer_stack.duckdb,
    env = env,
    synthesizer = synthesizer
)
download_stack.add_stack_dependency(s3_stack)
download_stack.add_stack_dependency(db_stack)
download_stack.add_stack_dependency(list_stack)
download_stack.add_stack_dependency(layer_stack)

build_stack = OsintBuild(
    app, 'OsintBuild',
    duckdb_layer = layer_stack.duckdb,
    env = env,
    synthesizer = synthesizer
)
build_stack.add_stack_dependency(s3_stack)
build_stack.add_stack_dependency(db_stack)
build_stack.add_stack_dependency(layer_stack)

update_stack = OsintUpdate(
    app, 'OsintUpdate',
    env = env,
    synthesizer = synthesizer
)
update_stack.add_stack_dependency(s3_stack)
update_stack.add_stack_dependency(db_stack)

cdk.Tags.of(app).add('Alias','osint')
cdk.Tags.of(app).add('Domain','lukach.io')
cdk.Tags.of(app).add('GitHub','https://github.com/jblukach/osint')

app.synth()
