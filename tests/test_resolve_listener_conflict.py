"""Untrusted OS-listener observations never grant native authority or control apps."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock,patch
from scripts import resolve_connection as c


def row(pid,name,address='*:49153',family='IPv4',uid=None,state='LISTEN'):
    uid=os.getuid() if uid is None else uid
    return f'p{pid}\nc{name}\nu{uid}\nf4\nt{family}\nn{address}\nTST={state}\nTQR=0\nTQS=0\n'.encode()

class ListenerParserTests(unittest.TestCase):
    def names(self,data):return c._overlapping_listener_names(data,os.getuid())
    def test_exact_observed_overlap_and_own_shared_socket_are_distinguished(self):
        own=row(10,'Resolve')+row(11,'fuscript')
        self.assertEqual(self.names(own),[])
        self.assertEqual(self.names(own+row(12,'Ollama','127.0.0.1:49153')),['Ollama'])
        self.assertEqual(self.names(row(12,'Ollama','127.0.0.1:49153')),[])
    def test_only_overlapping_local_listen_addresses_of_same_family_count(self):
        own=row(10,'Resolve')
        for addr,family,state,uid in [('127.0.0.1:11434','IPv4','LISTEN',os.getuid()),
             ('192.168.1.2:49153','IPv4','LISTEN',os.getuid()),
             ('127.0.0.1:49153','IPv4','ESTABLISHED',os.getuid()),
             ('[::1]:49153','IPv6','LISTEN',os.getuid()),
             ('127.0.0.1:49153','IPv4','LISTEN',os.getuid()+1)]:
            with self.subTest(addr=addr,family=family,state=state,uid=uid):
                self.assertEqual(self.names(own+row(12,'Ollama',addr,family,uid,state)),[])
        self.assertEqual(self.names(row(10,'Resolve',family='IPv6')+row(12,'Ollama','[::1]:49153','IPv6')),['Ollama'])
    def test_malformed_or_truncated_observation_never_yields_a_partial_conflict(self):
        valid=row(10,'Resolve')+row(12,'Ollama','127.0.0.1:49153')
        bad=[valid[:-1],valid+b'p15\n',valid.replace(b'p12',b'p-12'),valid.replace(b'p12',b'p0'),
             valid.replace(b'cOllama',b'cOllama\x1b[31m'),valid.replace(b'cOllama',b'c'+b'a'*65),
             valid.replace(b'cOllama',b'cOllama\ncOther'),valid.replace(b'TST=LISTEN',b'TST=LISTEN\nTST=LISTEN',1),
             valid.replace(b'TQR=0',b'TQR=0\nTQR=1',1),valid.replace(b'u'+str(os.getuid()).encode()+b'\n',b'',1),
             valid+row(12,'duplicate'),valid+b'\xff\n',valid+b'xunknown\n',b'x'* (c._LISTENER_LIMIT+1)]
        for value in bad:
            with self.subTest(sample=value[:35]):self.assertEqual(self.names(value),[])

class Child:
    def __init__(self,data=b'',code=0,hang=False):
        self.data=data;self.code=code;self.hang=hang;self.returncode=None;self.kill_count=0
        self.entered=asyncio.Event();self.done=asyncio.Event();self.stdout=self
    async def read(self,n):
        self.entered.set()
        if self.hang:await self.done.wait()
        if self.data:part,self.data=self.data[:n],self.data[n:];return part
        self.returncode=self.code;self.done.set();return b''
    async def wait(self):
        if self.returncode is None:await self.done.wait()
        return self.returncode
    def kill(self):self.kill_count+=1;self.returncode=-9;self.done.set()

class ListenerProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_readonly_command_and_accurate_message(self):
        child=Child(row(10,'Resolve')+row(12,'Ollama','127.0.0.1:49153'))
        with patch.object(c.sys,'platform','darwin'),patch.object(c.asyncio,'create_subprocess_exec',AsyncMock(return_value=child)) as spawn:
            message=await c._listener_conflict_message()
        self.assertIn('Ollama',message);self.assertIn('仅隐藏',message);self.assertEqual(child.kill_count,0)
        self.assertEqual(spawn.call_args.args,c._LISTENER_COMMAND)
        self.assertEqual(spawn.call_args.kwargs['stderr'],asyncio.subprocess.DEVNULL)
        self.assertNotIn('shell',spawn.call_args.kwargs)
    async def test_oversized_or_hanging_probe_only_kills_its_own_child(self):
        for child in (Child(b'x'*(c._LISTENER_LIMIT+1)),Child(hang=True)):
            with patch.object(c.sys,'platform','darwin'),patch.object(c.asyncio,'create_subprocess_exec',AsyncMock(return_value=child)):
                self.assertIsNone(await c._listener_conflict_message())
            self.assertEqual(child.kill_count,1)
    async def test_cancellation_propagates_and_reaps_own_probe(self):
        child=Child(hang=True)
        with patch.object(c.sys,'platform','darwin'),patch.object(c.asyncio,'create_subprocess_exec',AsyncMock(return_value=child)):
            task=asyncio.create_task(c._listener_conflict_message());await child.entered.wait();task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(child.kill_count,1)
    async def test_absence_permissions_and_unsupported_platform_leave_no_conflict_claim(self):
        for child in (Child(b'',1),Child(b'bad data',2)):
            with patch.object(c.sys,'platform','darwin'),patch.object(c.asyncio,'create_subprocess_exec',AsyncMock(return_value=child)):
                self.assertIsNone(await c._listener_conflict_message())
        with patch.object(c.sys,'platform','darwin'),patch.object(c.asyncio,'create_subprocess_exec',AsyncMock(side_effect=PermissionError)):
            self.assertIsNone(await c._listener_conflict_message())
        with patch.object(c.sys,'platform','linux'),patch.object(c.asyncio,'create_subprocess_exec',AsyncMock()) as spawn:
            self.assertIsNone(await c._listener_conflict_message());spawn.assert_not_awaited()

    async def test_slow_process_creation_is_inside_the_same_timeout(self):
        async def slow(*args,**kwargs):await asyncio.sleep(60)
        with patch.object(c.sys,'platform','darwin'),patch.object(c.asyncio,'create_subprocess_exec',side_effect=slow):
            self.assertIsNone(await c._listener_conflict_message())
