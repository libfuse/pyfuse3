#!/usr/bin/env python3
# -*- coding: utf-8 -*-
'''
test_fs.py - Unit tests for pyfuse3.

Copyright © 2015 Nikolaus Rath <Nikolaus.org>

This file is part of pyfuse3. This work may be distributed under
the terms of the GNU LGPL.
'''

import sys

import pytest

if __name__ == '__main__':
    sys.exit(pytest.main([__file__] + sys.argv[1:]))

import ctypes
import errno
import logging
import multiprocessing
import os
import re
import select
import stat
import threading
import time

import trio

import pyfuse3
from pyfuse3 import (
    EntryAttributes,
    FileHandleT,
    FileInfo,
    FUSEError,
    InodeT,
    PollHandle,
    ReaddirToken,
    RequestContext,
)
from util import cleanup, fuse_test_marker, umount, wait_for_mount

pytestmark = fuse_test_marker()


def get_mp():
    # We can't use forkserver because we have to make sure
    # that the server inherits the per-test stdout/stderr file
    # descriptors.
    if hasattr(multiprocessing, 'get_context'):
        mp = multiprocessing.get_context('fork')
    else:
        # Older versions only support *fork* anyway
        mp = multiprocessing  # type: ignore[assignment]
    if threading.active_count() != 1:
        raise RuntimeError("Multi-threaded test running is not supported")

    return mp


@pytest.fixture()
def testfs(tmpdir):
    yield from _mount_fs(tmpdir, Fs)


@pytest.fixture()
def pollfs(tmpdir):
    yield from _mount_fs(tmpdir, PollTestFs)


def _mount_fs(tmpdir, fs_class):
    mnt_dir = str(tmpdir)
    mp = get_mp()
    with mp.Manager() as mgr:
        cross_process = mgr.Namespace()
        mount_process = mp.Process(target=run_fs, args=(mnt_dir, cross_process, fs_class))

        mount_process.start()
        try:
            wait_for_mount(mount_process, mnt_dir)
            yield (mnt_dir, cross_process)
        except:
            cleanup(mount_process, mnt_dir)
            raise
        else:
            umount(mount_process, mnt_dir)


def test_readdir(testfs):
    (mnt_dir, fs_state) = testfs
    # Exercises opendir + readdir inside the mounted daemon. This also runs the
    # ``assert token.plus is True`` invariant in Fs.readdir, confirming that a
    # normal kernel negotiates FUSE_READDIRPLUS and that ReaddirToken.plus is
    # readable from Python.
    assert os.listdir(mnt_dir) == ['message']


def test_invalidate_entry(testfs):
    (mnt_dir, fs_state) = testfs
    path = os.path.join(mnt_dir, 'message')
    os.stat(path)
    assert fs_state.lookup_called
    fs_state.lookup_called = False
    os.stat(path)
    assert not fs_state.lookup_called

    # Hardcoded sleeptimes - sorry! Needed because of the special semantics of
    # invalidate_entry()
    pyfuse3.setxattr(mnt_dir, 'command', b'forget_entry')
    time.sleep(1.1)
    os.stat(path)
    assert fs_state.lookup_called


def test_invalidate_inode(testfs):
    (mnt_dir, fs_state) = testfs
    with open(os.path.join(mnt_dir, 'message'), 'r') as fh:
        assert fh.read() == 'hello world\n'
        assert fs_state.read_called
        fs_state.read_called = False
        fh.seek(0)
        assert fh.read() == 'hello world\n'
        assert not fs_state.read_called

        pyfuse3.setxattr(mnt_dir, 'command', b'forget_inode')
        fh.seek(0)
        assert fh.read() == 'hello world\n'
        assert fs_state.read_called


def test_notify_store(testfs):
    (mnt_dir, fs_state) = testfs
    with open(os.path.join(mnt_dir, 'message'), 'r') as fh:
        pyfuse3.setxattr(mnt_dir, 'command', b'store')
        fs_state.read_called = False
        assert fh.read() == 'hello world\n'
        assert not fs_state.read_called


def test_notify_poll(pollfs):
    (mnt_dir, fs_state) = pollfs
    path = os.path.join(mnt_dir, 'message')

    with open(path, 'rb', buffering=0) as fh:
        poller = select.poll()
        poller.register(fh.fileno(), select.POLLPRI)

        events = []

        def poll_wait():
            events.extend(poller.poll(5000))

        thread = threading.Thread(target=poll_wait)
        thread.start()

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not fs_state.poll_handle_received:
            time.sleep(0.01)

        assert fs_state.poll_called
        assert fs_state.poll_handle_received
        assert not events

        pyfuse3.setxattr(path, 'command', b'poll_ready')
        thread.join(5)
        assert not thread.is_alive()
        assert events
        assert events[0][0] == fh.fileno()
        assert events[0][1] & select.POLLPRI


def test_entry_timeout(testfs):
    (mnt_dir, fs_state) = testfs
    fs_state.entry_timeout = 1
    path = os.path.join(mnt_dir, 'message')

    os.stat(path)
    assert fs_state.lookup_called
    fs_state.lookup_called = False
    os.stat(path)
    assert not fs_state.lookup_called

    time.sleep(fs_state.entry_timeout * 1.1)
    fs_state.lookup_called = False
    os.stat(path)
    assert fs_state.lookup_called


def test_attr_timeout(testfs):
    (mnt_dir, fs_state) = testfs
    fs_state.attr_timeout = 1
    with open(os.path.join(mnt_dir, 'message'), 'r') as fh:
        os.fstat(fh.fileno())
        assert fs_state.getattr_called
        fs_state.getattr_called = False
        os.fstat(fh.fileno())
        assert not fs_state.getattr_called

        time.sleep(fs_state.attr_timeout * 1.1)
        fs_state.getattr_called = False
        os.fstat(fh.fileno())
        assert fs_state.getattr_called


def test_terminate(tmpdir):
    mnt_dir = str(tmpdir)
    mp = get_mp()
    with mp.Manager() as mgr:
        fs_state = mgr.Namespace()
        mount_process = mp.Process(target=run_fs, args=(mnt_dir, fs_state))

        mount_process.start()
        try:
            wait_for_mount(mount_process, mnt_dir)
            pyfuse3.setxattr(mnt_dir, 'command', b'terminate')
            mount_process.join(5)
            assert mount_process.exitcode is not None
        except:
            cleanup(mount_process, mnt_dir)
            raise


class Fs(pyfuse3.Operations):
    def __init__(self, cross_process):
        super(Fs, self).__init__()
        self.hello_name = b"message"
        self.hello_inode = pyfuse3.ROOT_INODE + 1
        self.hello_data = b"hello world\n"
        self.status = cross_process
        self.lookup_cnt = 0
        self.status.getattr_called = False
        self.status.lookup_called = False
        self.status.read_called = False
        self.status.entry_timeout = 99999
        self.status.attr_timeout = 99999

    async def getattr(self, inode: InodeT, ctx: RequestContext | None = None) -> EntryAttributes:
        entry = EntryAttributes()
        if inode == pyfuse3.ROOT_INODE:
            entry.st_mode = stat.S_IFDIR | 0o755
            entry.st_size = 0
        elif inode == self.hello_inode:
            entry.st_mode = stat.S_IFREG | 0o644
            entry.st_size = len(self.hello_data)
        else:
            raise pyfuse3.FUSEError(errno.ENOENT)

        stamp = int(1438467123.985654 * 1e9)
        entry.st_atime_ns = stamp
        entry.st_ctime_ns = stamp
        entry.st_mtime_ns = stamp
        entry.st_gid = os.getgid()
        entry.st_uid = os.getuid()
        entry.st_ino = inode
        entry.entry_timeout = self.status.entry_timeout
        entry.attr_timeout = self.status.attr_timeout

        self.status.getattr_called = True
        return entry

    async def forget(self, inode_list):
        for inode, cnt in inode_list:
            if inode == self.hello_inode:
                self.lookup_cnt -= 1
                assert self.lookup_cnt >= 0
            else:
                assert inode == pyfuse3.ROOT_INODE

    async def lookup(
        self, parent_inode: InodeT, name: bytes, ctx: RequestContext
    ) -> EntryAttributes:
        if parent_inode != pyfuse3.ROOT_INODE or name != self.hello_name:
            raise pyfuse3.FUSEError(errno.ENOENT)
        self.lookup_cnt += 1
        self.status.lookup_called = True
        return await self.getattr(self.hello_inode, ctx)

    async def opendir(self, inode, ctx):
        if inode != pyfuse3.ROOT_INODE:
            raise pyfuse3.FUSEError(errno.ENOENT)
        # For simplicity, we use the inode as file handle
        return FileHandleT(inode)

    async def readdir(self, fh: FileHandleT, start_id: int, token: ReaddirToken) -> None:
        assert fh == pyfuse3.ROOT_INODE
        # A normal Linux kernel always negotiates FUSE_READDIRPLUS, so token.plus
        # must be True here. The plain-readdir path (token.plus is False) can only
        # be reached with a client that issues FUSE_READDIR, such as gVisor.
        assert token.plus is True
        if start_id == 0:
            pyfuse3.readdir_reply(token, self.hello_name, await self.getattr(self.hello_inode), 1)
        return

    async def open(self, inode, flags, ctx):
        if inode != self.hello_inode:
            raise pyfuse3.FUSEError(errno.ENOENT)
        if flags & os.O_RDWR or flags & os.O_WRONLY:
            raise pyfuse3.FUSEError(errno.EACCES)
        # For simplicity, we use the inode as file handle
        return FileInfo(fh=FileHandleT(inode))

    async def read(self, fh, off, size):
        assert fh == self.hello_inode
        self.status.read_called = True
        return self.hello_data[off : off + size]

    async def setxattr(self, inode, name, value, ctx):
        if inode != pyfuse3.ROOT_INODE or name != b'command':
            raise FUSEError(errno.ENOTSUP)

        if value == b'forget_entry':
            pyfuse3.invalidate_entry_async(pyfuse3.ROOT_INODE, self.hello_name)

            # Make sure that the request is pending before we return
            await trio.sleep(0.1)

        elif value == b'forget_inode':
            pyfuse3.invalidate_inode(self.hello_inode)

        elif value == b'store':
            pyfuse3.notify_store(self.hello_inode, offset=0, data=self.hello_data)

        elif value == b'terminate':
            pyfuse3.terminate()

        else:
            raise FUSEError(errno.EINVAL)


class PollTestFs(Fs):
    def __init__(self, cross_process):
        super().__init__(cross_process)
        self.poll_handle: PollHandle | None = None
        self.status.poll_called = False
        self.status.poll_handle_received = False
        self.status.poll_ready = False

    async def poll(
        self,
        inode: InodeT,
        fh: FileHandleT,
        poll_handle: PollHandle | None,
        ctx: RequestContext,
    ) -> int:
        assert inode == self.hello_inode
        assert fh == self.hello_inode

        self.status.poll_called = True

        if poll_handle is not None:
            self.poll_handle = poll_handle
            self.status.poll_handle_received = True

        if self.status.poll_ready:
            return select.POLLPRI

        return 0

    async def setxattr(self, inode, name, value, ctx):
        if value != b"poll_ready":
            return await super().setxattr(inode, name, value, ctx)

        if inode != self.hello_inode or name != b"command":
            raise FUSEError(errno.ENOTSUP)

        self.status.poll_ready = True

        if self.poll_handle is None:
            raise FUSEError(errno.EINVAL)

        self.poll_handle.notify()
        self.poll_handle = None


class ParallelDiropsFs(Fs):
    '''A lookup of ``slow`` waits until a lookup of ``fast`` arrives in the same
    directory, or until the test sets ``release_slow``.'''

    enable_parallel_dirops = True

    def __init__(self, cross_process):
        super().__init__(cross_process)
        self.fast_arrived = trio.Event()
        self.status.slow_waiting = False
        self.status.release_slow = False
        self.status.slow_released_by = None

    async def lookup(
        self, parent_inode: InodeT, name: bytes, ctx: RequestContext
    ) -> EntryAttributes:
        if name == b'slow':
            self.status.slow_waiting = True
            # release_slow is a Manager proxy, which cannot wake a waiter, so
            # this loop polls it. The timeout only keeps a broken run from
            # hanging.
            with trio.move_on_after(30):
                while not (self.fast_arrived.is_set() or self.status.release_slow):
                    await trio.sleep(0.01)
            self.status.slow_released_by = 'fast' if self.fast_arrived.is_set() else 'test'
            raise FUSEError(errno.ENOENT)
        if name == b'fast':
            self.fast_arrived.set()
            raise FUSEError(errno.ENOENT)
        return await super().lookup(parent_inode, name, ctx)


class SerialDiropsFs(ParallelDiropsFs):
    enable_parallel_dirops = False


def libfuse_version() -> int:
    '''FUSE_VERSION of the libfuse that pyfuse3 links: major * 100 + minor.'''
    return ctypes.CDLL(pyfuse3.__file__).fuse_version()


def kernel_version() -> tuple[int, int]:
    match = re.match(r'(\d+)\.(\d+)', os.uname().release)
    assert match is not None
    return (int(match.group(1)), int(match.group(2)))


@pytest.fixture(params=[ParallelDiropsFs, SerialDiropsFs], ids=['parallel', 'serial'])
def diropsfs(tmpdir, request):
    if not sys.platform.startswith('linux'):
        pytest.skip('the test expects the lookup lock of the Linux FUSE module')
    if request.param.enable_parallel_dirops:
        if libfuse_version() < 317:
            pytest.skip('libfuse before 3.17 never passes FUSE_PARALLEL_DIROPS to the kernel')
        if kernel_version() < (4, 7):
            pytest.skip('Linux before 4.7 (FUSE protocol 7.25) has no FUSE_PARALLEL_DIROPS')
    for mnt_dir, fs_state in _mount_fs(tmpdir, request.param):
        yield (mnt_dir, fs_state, request.param.enable_parallel_dirops)


def test_parallel_dirops(diropsfs):
    (mnt_dir, fs_state, parallel) = diropsfs
    # Daemon threads and bounded joins: if the file system hangs, the test
    # fails, and the fixture stops the file system process. That ends the
    # FUSE connection and releases the blocked lookups.
    slow = threading.Thread(
        target=os.path.exists, args=(os.path.join(mnt_dir, 'slow'),), daemon=True
    )
    fast = threading.Thread(
        target=os.path.exists, args=(os.path.join(mnt_dir, 'fast'),), daemon=True
    )
    slow.start()
    try:
        deadline = time.monotonic() + 5
        while not fs_state.slow_waiting:
            assert time.monotonic() < deadline, 'the lookup of slow never arrived'
            time.sleep(0.01)
        fast.start()
        # Without enable_parallel_dirops, the kernel holds the lookup of fast
        # until the lookup of slow returns, and slow returns only on release.
        fast.join(timeout=10 if parallel else 1)
        assert fast.is_alive() is not parallel
    finally:
        fs_state.release_slow = True
        deadline = time.monotonic() + 10
        for thread in (slow, fast):
            if thread.ident is not None:
                thread.join(timeout=max(0, deadline - time.monotonic()))
    assert not slow.is_alive(), 'the lookup of slow did not return'
    assert not fast.is_alive(), 'the lookup of fast did not return'
    assert fs_state.slow_released_by == ('fast' if parallel else 'test')


def run_fs(mountpoint, cross_process, fs_class=Fs):
    # Logging (note that we run in a new process, so we can't
    # rely on direct log capture and instead print to stdout)
    root_logger = logging.getLogger()
    formatter = logging.Formatter(
        '%(asctime)s.%(msecs)03d %(levelname)s %(funcName)s(%(threadName)s): %(message)s',
        datefmt="%M:%S",
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(formatter)
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.DEBUG)

    testfs = fs_class(cross_process)
    fuse_options = set(pyfuse3.default_options)
    fuse_options.add('fsname=pyfuse3_testfs')
    pyfuse3.init(testfs, mountpoint, fuse_options)
    try:
        trio.run(pyfuse3.main)
    finally:
        pyfuse3.close()
