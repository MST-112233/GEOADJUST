"""Independent planar Bowditch traverse engine. Angles clockwise from backsight."""
import math
import re
import pandas as pd


def angle(value):
    s = str(value).strip()
    try:
        a = float(s)
    except ValueError:
        parts = re.split(r'[\s:°º\'"′″]+', s.strip(' \t°º\'"′″'))
        if len(parts) != 3:
            raise ValueError(f'Invalid angle: {s}; use decimal degrees or D:M:S.')
        d, m, sec = map(float, parts)
        if d < 0 or d != int(d) or not 0 <= m < 60 or m != int(m) or not 0 <= sec < 60:
            raise ValueError(f'Invalid DMS: {s}')
        a = d + m/60 + sec/3600
    if not math.isfinite(a) or not 0 <= a < 360:
        raise ValueError('Angles must be in [0, 360) degrees.')
    return a


def adjust_traverse(df, start, end=None, mode='bearing', initial_bearing=None, closing_angle=None, final_bearing=None):
    """start/end are (E,N). In angle mode first row angle is blank; subsequent
    rows contain clockwise angles from backsight to foresight. Optional closing
    angle and known outgoing bearing permit equal angular corrections.
    """
    if mode not in ('bearing', 'angle'):
        raise ValueError('Unknown observation mode.')
    closed = end is None
    end = start if closed else end
    start, end = tuple(map(float,start)), tuple(map(float,end))
    if not all(map(math.isfinite, start+end)):
        raise ValueError('Control coordinates must be finite.')
    field = 'Bearing' if mode == 'bearing' else 'Angle'
    cols = ['From','To',field,'Distance']
    if not set(cols).issubset(df.columns):
        raise ValueError('Required columns: '+', '.join(cols))
    rows = df[cols].dropna(how='all').to_dict('records')
    if len(rows) < (3 if closed else 2):
        raise ValueError('Insufficient traverse legs.')
    names=[]; lengths=[]; values=[]
    for i,r in enumerate(rows):
        a,b = [str(r[k]).strip() if pd.notna(r[k]) else '' for k in ('From','To')]
        if not a or not b or a == b or (i and a != names[-1]):
            raise ValueError(f'Row {i+1}: invalid or disconnected station sequence.')
        if not i: names.append(a)
        names.append(b)
        d=float(r['Distance'])
        if not math.isfinite(d) or d <= 0: raise ValueError(f'Row {i+1}: distance must be positive and finite.')
        lengths.append(d)
        if mode == 'angle' and i == 0:
            if pd.notna(r[field]) and str(r[field]).strip(): raise ValueError('First Angle must be blank; use the initial bearing control.')
            values.append(None)
        else: values.append(angle(r[field]))
    if closed != (names[0] == names[-1]) or len(set(names[:-1])) != len(names)-1 or (not closed and names[-1] in names[:-1]):
        raise ValueError('Use a simple sequential loop or link with distinct intermediate stations.')
    angular_error=None; angular_correction=0.0
    if mode == 'bearing': bearings=values[:]
    else:
        first=angle(initial_bearing)
        def propagate(c):
            bs=[first]
            for v in values[1:]: bs.append((bs[-1]+180+v+c)%360)
            return bs
        bearings=propagate(0)
        if closing_angle is not None:
            target=first if closed else angle(final_bearing)
            terminal=(bearings[-1]+180+angle(closing_angle))%360
            angular_error=(terminal-target+180)%360-180
            angular_correction=-angular_error/len(rows)
            bearings=propagate(angular_correction)
    de=[d*math.sin(math.radians(b)) for d,b in zip(lengths,bearings)]
    dn=[d*math.cos(math.radians(b)) for d,b in zip(lengths,bearings)]
    total=math.fsum(lengths); fe=math.fsum(de)-(end[0]-start[0]); fn=math.fsum(dn)-(end[1]-start[1]); f=math.hypot(fe,fn)
    e,n=start; ue,un=start
    stations=[dict(Station=names[0],Easting=e,Northing=n,Status='Fixed start')]; raw=[(e,n)]; legs=[]
    for i,d in enumerate(lengths):
        ce,cn=-fe*d/total,-fn*d/total
        ae,an=de[i]+ce,dn[i]+cn
        e+=ae; n+=an; ue+=de[i]; un+=dn[i]; raw.append((ue,un))
        legs.append({'From':names[i],'To':names[i+1],field+' observed (deg)':values[i], 'Bearing used (deg)':bearings[i],'Distance (m)':d,'dE (m)':de[i],'dN (m)':dn[i],'cE (m)':ce,'cN (m)':cn,'Adj dE (m)':ae,'Adj dN (m)':an,'Adj bearing (deg)':math.degrees(math.atan2(ae,an))%360 if math.hypot(ae,an)>1e-12 else None,'Adj distance (m)':math.hypot(ae,an)})
        stations.append(dict(Station=names[i+1],Easting=e,Northing=n,Status='Fixed end' if i==len(lengths)-1 else 'Adjusted'))
    return dict(stations=pd.DataFrame(stations),legs=pd.DataFrame(legs),raw=raw,total=total,fe=fe,fn=fn,misclosure=f,precision=total/f if f>1e-10 else math.inf,angular_error=angular_error,angular_correction=angular_correction,closing_angle=closing_angle,final_bearing=final_bearing,initial_bearing=initial_bearing,remaining=math.hypot(e-end[0],n-end[1]),closed=closed,mode=mode)
