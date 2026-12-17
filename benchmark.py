import numpy as np,time,json,tracemalloc
tracemalloc.start()
t=time.perf_counter()
u=time.process_time()
x=np.linspace(-2.14,0.9,1344)
y=np.linspace(-1.05,1.05,912)
c=x+1j*y[:,None]
z=np.zeros_like(c)
for i in range(100):
    mask=np.abs(z)<=2
    z[mask]=z[mask]**2+c[mask]
count=int((np.abs(z)<=2).sum())
cpu=time.process_time()-u
elapsed=time.perf_counter()-t
peak=tracemalloc.get_traced_memory()[1]/2**20
tracemalloc.stop()
print(json.dumps(dict(cpu=cpu,elapsed=elapsed,peak=peak,count=count)))
