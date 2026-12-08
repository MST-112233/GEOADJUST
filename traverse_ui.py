import io
import math
from xml.sax.saxutils import escape
import pandas as pd
from network_2d import adjust_traverse


def summary(r):
    return [('Traverse type','Closed loop' if r['closed'] else 'Link'),('Observation mode',r['mode']),('Total observed distance (m)',f"{r['total']:.3f}"),('Easting misclosure (m)',f"{r['fe']:.6f}"),('Northing misclosure (m)',f"{r['fn']:.6f}"),('Linear misclosure (m)',f"{r['misclosure']:.6f}"),('Relative precision',f"1:{r['precision']:,.0f}" if math.isfinite(r['precision']) else 'Zero within numerical tolerance'),('Angular misclosure (arcsec)',f"{r['angular_error']*3600:.3f}" if r['angular_error'] is not None else 'Not evaluated'),('Angular correction per angle (arcsec)',f"{r['angular_correction']*3600:.3f}" if r['angular_error'] is not None else 'Not applied'),('Initial bearing',str(r['initial_bearing']) if r['mode']=='angle' else 'Not applicable'),('Closing angle',str(r['closing_angle']) if r['closing_angle'] is not None else 'Not supplied'),('Known outgoing bearing',str(r['final_bearing']) if r['final_bearing'] is not None else 'Not supplied'),('Remaining linear misclosure (m)',f"{r['remaining']:.9f}")]


def make_pdf(r, project):
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, LongTable, TableStyle, PageBreak
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    buf=io.BytesIO(); styles=getSampleStyleSheet(); story=[]
    def heading(s): story.append(Paragraph(escape(s),styles['Heading2']))
    def table(df):
        data=[[Paragraph(escape(str(c)),styles['Normal']) for c in df.columns]]
        for row in df.itertuples(index=False,name=None):
            data.append([Paragraph(escape('' if pd.isna(v) else f'{v:.6f}' if isinstance(v,float) else str(v)),styles['Normal']) for v in row])
        t=LongTable(data,repeatRows=1,colWidths=[760/len(df.columns)]*len(df.columns)); t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#dce8ef')),('GRID',(0,0),(-1,-1),.3,colors.grey),('VALIGN',(0,0),(-1,-1),'TOP')])); story.append(t)
    story.append(Paragraph('GEOADJUST | 2D Traverse Adjustment',styles['Title'])); story.append(Paragraph(escape(project),styles['Heading2'])); story.append(Paragraph('Bowditch (Compass Rule). Grid bearings clockwise from north; horizontal grid distances in metres. Relative precision is based on linear misclosure before Bowditch correction, after any angular correction.',styles['Normal']))
    heading('Adjustment summary'); table(pd.DataFrame(summary(r),columns=['Parameter','Result']))
    heading('Adjusted station coordinates (m)'); table(r['stations'].round(3))
    legs=r['legs']; heading('Observations and coordinate increments'); table(legs.iloc[:,:7]); heading('Bowditch corrections and adjusted observations'); table(legs.iloc[:,[0,1,7,8,9,10,11,12]])
    story.append(Spacer(1,10)); story.append(Paragraph('Bowditch is not least squares; no statistical uncertainty or Chi-square test is inferred. Angular closure is evaluated only when a closing angle is supplied.',styles['Normal']))
    def footer(c,d): c.setFont('Helvetica',9); c.drawString(36,20,'GEOADJUST | Bowditch traverse'); c.drawRightString(806,20,f'Page {d.page}')
    SimpleDocTemplate(buf,pagesize=landscape(A4),leftMargin=36,rightMargin=36,topMargin=30,bottomMargin=36).build(story,onFirstPage=footer,onLaterPages=footer)
    return buf.getvalue()


def render_traverse():
    import streamlit as st
    st.header('2D Traverse Adjustment'); st.caption('Bowditch Method (Compass Rule)')
    project=st.text_input('Project name', 'Traverse Survey',key='tr2_project')
    kind=st.radio('Traverse type',['Closed loop','Link (known start and end)'],key='tr2_kind')
    mode=st.radio('Observation type',['Bearing','Angle'],key='tr2_mode').lower()
    st.info('Use grid bearings clockwise from north and horizontal grid distances in metres. Angles may be decimal degrees or D:M:S (e.g. 90:15:30).')
    c1,c2=st.columns(2); start=(c1.number_input('Start Easting (m)',value=1000.,format='%.3f',key='tr2_e'),c2.number_input('Start Northing (m)',value=1000.,format='%.3f',key='tr2_n'))
    end=None
    if kind.startswith('Link'):
        end=(c1.number_input('End Easting (m)',value=1100.,format='%.3f',key='tr2_ee'),c2.number_input('End Northing (m)',value=1100.,format='%.3f',key='tr2_nn'))
    initial=closing=final=None
    if mode=='angle':
        st.caption('Angles are clockwise from backsight to foresight at each From station. Leave the first Angle blank; supply the first leg bearing below.')
        initial=st.text_input('Known first leg bearing','90:00:00',key='tr2_initial')
        if st.checkbox('Apply angular closure adjustment',key='tr2_angular'):
            closing=st.text_input('Closing angle at final station','90:00:00',key='tr2_closing')
            if end is not None: final=st.text_input('Known outgoing bearing at final station','0:00:00',key='tr2_final')
    field=mode.title(); cols=['From','To',field,'Distance']; sample=pd.DataFrame([['A','B','90:00:00' if mode=='bearing' else '',100],['B','C','0:00:00' if mode=='bearing' else '90:00:00',100],['C','D','270:00:00' if mode=='bearing' else '90:00:00',100],['D','A' if end is None else 'E','180:00:00' if mode=='bearing' else '90:00:00',100.02]],columns=cols)
    st.download_button('Download CSV example',sample.to_csv(index=False),'traverse_'+mode+'.csv','text/csv',key='tr2_template')
    method=st.radio('Data input',['Manual key-in','Upload CSV / Excel'],key='tr2_input')
    if method=='Manual key-in':
        df=st.data_editor(pd.DataFrame({c:pd.Series(dtype='float64' if c=='Distance' else 'str') for c in cols}),num_rows='dynamic',key='tr2_editor_'+mode,use_container_width=True)
    else:
        f=st.file_uploader('Upload observations',type=['csv','xlsx'],key='tr2_upload_'+mode)
        if f is None: return
        try:
            df=pd.read_csv(f,dtype=str) if f.name.lower().endswith('.csv') else pd.read_excel(f,dtype=str)
            df.columns=df.columns.str.strip(); st.dataframe(df)
        except Exception as exc: st.error(str(exc)); return
    if df.empty: return
    # Recompute from current inputs on every rerun, avoiding stale downloads.
    try:
        r=adjust_traverse(df,start,end,mode,initial,closing,final)
    except (ValueError,TypeError,OverflowError) as exc: st.warning(str(exc)); return
    st.subheader('Adjustment results'); st.dataframe(pd.DataFrame(summary(r),columns=['Parameter','Result']),hide_index=True)
    st.subheader('Adjusted coordinates'); st.dataframe(r['stations'].round(3),hide_index=True)
    st.subheader('Observations and corrections'); st.dataframe(r['legs'].round(6),hide_index=True)
    st.download_button('Download PDF report',make_pdf(r,project),'2D_Traverse_Report.pdf','application/pdf',key='tr2_pdf')
    st.download_button('Download adjusted coordinates CSV',r['stations'].to_csv(index=False,float_format='%.3f'),'2D_Traverse_Coordinates.csv','text/csv',key='tr2_csv')
