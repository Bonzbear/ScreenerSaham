import streamlit as st

pg = st.navigation([
    st.Page("ScreenerIDX.py", title="Screener Saham", icon="📈", default=True),
    st.Page("pages/Hitung_Persen.py", title="Hitung Persen", icon="🧮"),
])
pg.run()
