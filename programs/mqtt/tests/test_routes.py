"""Real local MQTT + installed Aamio peers. Explicit loopback-only transport backends."""
from contextlib import closing
import json
import os
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
import pytest
import paho.mqtt.publish as publish
from test_mqtt_pilot import broker, CHANNEL, NAME, NOWHERE, encode, line, free_ports, value, lan
from aamio import addons, transports
from aamio.runtime import Runtime
from aamio_mqtt import sensor as s


@pytest.mark.parametrize('name', ['serial','ble','sim-radio','earshot-link','lan','tcp'])
def test_route_and_receipt(tmp_path, monkeypatch, name):
    key = 'AB' * 21 + 'A'
    selected = [{"transport":name}]
    config = SimpleNamespace(routes=lambda _: selected)
    service = SimpleNamespace(config=config,profile_for=lambda _:dict(mode="sealed",challenge_window=300))
    endpoints = SimpleNamespace(partner_by_name=lambda _:dict(key=key),transport_service=lambda:service)
    def send(partner, data, local_send_until):
        assert data["valid_until"] == data["measured_at"] + 600 == local_send_until
        return {"via":"serial" if name=="lan" else "lan","status":"confirmed"}
    endpoints.send = send
    with closing(s.ledger(tmp_path)) as db:
        kw = dict(via=name,valid_for=600,interval=300 if name=="earshot-link" else 0)
        assert s.forward(endpoints,db,NAME,"b",key,value(),**kw)["status"]=="unknown"
        assert s.forward(endpoints,db,NAME,"b",key,value(),**kw)["status"]=="ignored"
        selected.append({"transport": name})
        with pytest.raises(ValueError):
            s.forward(endpoints,db,NAME,"b",key,value(seq=2),**kw)
        selected.pop()
        with pytest.raises(ValueError):
            s.forward(endpoints,db,NAME,"b",key,value(seq=2,source='overridden'),**kw)


@pytest.mark.parametrize("seconds,spacing",[(299,300),(300,1),(99999,360),(True,360)])
def test_sound_minimum(seconds,spacing):
    with pytest.raises(ValueError):
        s.validate_policy("earshot-link",seconds,spacing)


def test_window_and_elapsed(tmp_path):
    rt=SimpleNamespace(partner_by_name=lambda _:dict(key="A"*43))
    service=SimpleNamespace(config=SimpleNamespace(routes=lambda _: [dict(transport="earshot-link")]),
                            profile_for=lambda _:dict(mode="sealed",challenge_window=60))
    rt.transport_service=lambda:service
    with pytest.raises(ValueError, match="slow profile"):
        s.check_route(rt,"b","A"*43,"earshot-link")
    service.profile_for=lambda _:dict(mode="sealed",challenge_window=300)
    rt.send=lambda *a,**kw:dict(via='earshot-link',status='confirmed')
    now=int(time.time())
    with closing(s.ledger(tmp_path)) as db:
        def send(n,at):
            return s.forward(rt,db,NAME,"b","A"*43,value(seq=n,measured_at=at),
                             via="earshot-link",valid_for=600,interval=300)["status"]
        assert send(1,now-700)=="stale"
        assert send(1,now-400)=="confirmed"
        assert send(2,now-101)=="rate_limited"
        assert send(2,now-100)=="confirmed"


def test_minimum_airtime():
    info = dict(via="serial", sealed=True, least=42.5, seconds=880, max_content=512)
    svc = SimpleNamespace(limits=lambda pk,size: info)
    rt = SimpleNamespace(keys=SimpleNamespace(hash="testhash"),transport_service=lambda:svc)
    with pytest.raises(s.RouteRefused, match="validity_shorter_than_transmission"):
        s.preflight(rt, "A"*43, "serial", NAME, 42)
    s.preflight(rt, "A"*43, "serial", NAME, 43)
    for field, bad in [("max_content", 64), ("via", "lan"), ("sealed", False)]:
        saved = info[field]
        info[field] = bad
        with pytest.raises(s.RouteRefused, match="route_mismatch_or_too_small"):
            s.preflight(rt, "A"*43, "serial", NAME, 43)
        info[field] = saved


def link_env(via,one,two):
    if via=="sim-radio":
        return dict(os.environ,AAMIO_SIM_PORT=str(one),AAMIO_SIM_PEERS=str(two),
                    AAMIO_SIM_MAX_FRAME="64",AAMIO_SIM_SEED="sensor",AAMIO_SIM_DUPLICATE="0.10")
    if via=="earshot-link":
        return dict(os.environ,AAMIO_EARSHOT_AIR=str(one),AAMIO_EARSHOT_AIR_PEERS=f"{one},{two}",
                    AAMIO_EARSHOT_SPEED="5",AAMIO_EARSHOT_MODE="audible",AAMIO_EARSHOT_METHOD="hop")
    assert via=="lan"
    return lan(one,two)


@pytest.mark.parametrize("via",["lan","sim-radio","earshot-link"])
def test_local_broker_delivery(tmp_path,monkeypatch,via):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path/"state"))
    monkeypatch.setenv("XDG_STATE_HOME",str(tmp_path/"state"))
    monkeypatch.setenv("AAMIO_ADDONS","aamio_"+via.replace("-","_"))
    monkeypatch.setenv("AAMIO_HOME",str(tmp_path/"never"))
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    port,_=free_ports(socket.SOCK_STREAM)
    one,two=free_ports(socket.SOCK_DGRAM)
    a=Runtime(home=str(tmp_path/"a"),host=NOWHERE,archive=False)
    b=Runtime(home=str(tmp_path/"b"),host=NOWHERE,archive=False)
    try:
        a.partner_add("b",b.keys.public)
        b.partner_add("a",a.keys.public)
        for rt,other in [(a,"b"),(b,"a")]:
            if via=="earshot-link":
                transports.profile_add(rt,"slow",window=300,lifetime=3600)
                transports.bind(rt,other,via,profile="slow")
            else:
                transports.bind(rt,other,via)
        b.transport_service().environ=link_env(via,two,one)
        b.start(require_inbox=False)
        key=a.keys.public
        a.close()
        count=1 if via=="earshot-link" else 2
        cmd=[sys.executable,"-B","-m","aamio_mqtt.sensor","--home",str(a.home),"--to","b",
             "--expect-key="+b.keys.public,"--sensor",NAME,"--port",str(port),"--seconds","20",
             "--via",via,"--count",str(count),"--valid-for","480"]
        with broker(port):
            proc=subprocess.Popen(cmd,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                  env=link_env(via,one,two))
            try:
                for seq in range(1,count+1):
                    assert line(proc.stderr)=="listening"
                    publish.single(CHANNEL,encode(seq=seq),hostname="127.0.0.1",port=port,qos=1)
                out,err=proc.communicate(timeout=190 if via=="earshot-link" else 36)
                reply=json.loads(out)
                assert proc.returncode==0 and reply["status"]=="confirmed",(reply,err[-160:])
                if count>1:
                    assert [row["seq"] for row in reply["samples"]]==[1,2]
                messages=b.read(wait=5)
                assert len(messages)==count
                for i,msg in enumerate(messages,1):
                    assert msg["from_key"]==key and msg["verified"] and msg["known_contact"] and msg["encrypted"]
                    assert msg["channel"]==via
                    data=msg["body"]["data"]
                    assert data["seq"]==i and data["level_pct"]==42 and data["valid_until"]==data["measured_at"]+480
                assert not b.read(wait=0)
                service = b.transport_service()
                with service.lock:
                    receipts = service.carry().durable["incoming"]
                    assert len(receipts) == 1
                    assert next(iter(receipts.values()))["highest"] == count
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    finally:
        if not a.closed:
            a.close()
        b.close()
