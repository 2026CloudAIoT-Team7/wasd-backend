import sys, types, json, threading, time
from pathlib import Path
root=Path(__file__).resolve().parent
sys.path.insert(0, str(root))
fake_stomp=types.ModuleType('stomp')
class FakeListener: pass
fake_stomp.ConnectionListener=FakeListener
sys.modules['stomp']=fake_stomp
import main
from navigation_session import get_route,clear_route,save_route
from types import SimpleNamespace

class Client:
    def __init__(self): self.sent=[]; self.acked=[]
    def send(self, **kwargs): self.sent.append(kwargs)
    def ack(self, **kwargs): self.acked.append(kwargs)
client=Client()

# No real TMAP or broker calls: route calculation stub saves consistent route geometry.
def fake_route(req):
    start=req.current.model_dump()
    dest=req.destination.model_dump()
    pts=[{'sequence':0,'latitude':start['latitude'],'longitude':start['longitude']}, {'sequence':1,'latitude':dest['latitude'],'longitude':dest['longitude']}]
    session={'route_points':pts,'instructions':[], 'destination':dest, 'total_distance_m':1200.0,'estimated_time_sec':900}
    save_route(session)
    return SimpleNamespace(model_dump=lambda **kwargs: {'route_points':pts,'total_distance_m':1200.0,'estimated_time_sec':900})
main.TOPICS['request/route']=(main.RouteRequest,fake_route,'response/route')
main.get_route_points=fake_route

thread=threading.Thread(target=main.process_messages, args=(client,),daemon=True);thread.start()

def enqueue(topic,data,idx):
    payload = data if isinstance(data,bytes) else json.dumps(data).encode('utf-8')
    main.work_queue.put((topic,payload,f'ack-{idx}'))
    done=threading.Thread(target=main.work_queue.join,daemon=True);done.start();done.join(timeout=3)
    assert not done.is_alive(), f'worker hung on {topic}'

def get_sent(dest):
    return [json.loads(x['body']) for x in client.sent if x['destination']==dest]

route=json.loads((root/'test-json/route-test.json').read_text())
enqueue('request/route',route,1)
assert get_sent('/topic/response.route')[-1]['total_distance_m']==1200
assert get_route()['status']=='NAVIGATING'
enqueue('request/route/get',b'',2)
assert get_sent('/topic/response.route.get')[-1]['status']=='NAVIGATING'
# middle of line => NAVIGATING
lat=(route['current']['latitude']+route['destination']['latitude'])/2
lon=(route['current']['longitude']+route['destination']['longitude'])/2
def loc(lat,lon,tag):return {'latitude':lat,'longitude':lon,'heading':0,'timestamp':'2026-11-17T20:21:34+09:00','request_id':tag}
enqueue('request/location',loc(lat,lon,'mid'),3)
assert get_sent('/topic/response.location')[-1]['status']=='NAVIGATING'
for i in range(3):
    enqueue('request/location',loc(37.488,126.958,f'off-{i}'),4+i)
assert get_sent('/topic/response.location')[-1]['status']=='OFFROUTE'
assert get_sent('/topic/response.route')[-1]['rerouted'] is True
assert get_route()['status']=='NAVIGATING'
assert get_route()['destination']['latitude']==37.495
# confirm arrival clears state
enqueue('request/location',loc(37.495,126.955,'arrived'),7)
assert get_sent('/topic/response.location')[-1]['status']=='ARRIVED'
assert get_route()=={}
enqueue('request/route/get',b'',8)
assert get_sent('/topic/response.route.get')[-1]=={}
enqueue('request/route',b'not JSON',9)
assert get_sent('/topic/response.route')[-1]['status']=='ERROR'
assert len(client.acked)==9,client.acked
listener=main.NavigationListener(client)
frame=SimpleNamespace(headers={'destination':'/queue/request.route.get','ack':'extra'},body='')
listener.on_message(frame)
main.work_queue.join()
assert client.acked[-1]['id']=='extra'
print('PASS: route request, route get, mid location, 3x offroute auto reroute, ARRIVED clears session, invalid request, STOMP callback, ACK')
print('send count:',len(client.sent),'ack count:',len(client.acked))
