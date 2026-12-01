import streamlit as st
import math
import pandas as pd
import hashlib
import re
import random
import requests
from datetime import datetime
from supabase import create_client, Client

# ================================================================
# BASE DE DATOS (Supabase - persiste en Streamlit Cloud)
# ================================================================
def get_supabase() -> Client:
    return create_client(st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_KEY"])

def hash_password(pw):
    return hashlib.sha256(pw.encode()).hexdigest()

def registrar_usuario(nombre, correo, password):
    try:
        db = get_supabase()
        db.table("usuarios").insert({
            "nombre": nombre,
            "correo": correo,
            "password": hash_password(password),
            "fecha_reg": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }).execute()
        return True, "Registro exitoso."
    except Exception as e:
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            return False, "Ese correo ya esta registrado."
        return False, f"Error al registrar: {e}"

def login_usuario(correo, password):
    db = get_supabase()
    res = db.table("usuarios").select("id, nombre, plan, pronosticos_hoy, fecha_ultimo_uso").eq("correo", correo).eq("password", hash_password(password)).execute()
    if res.data:
        fila = res.data[0]
        db.table("usuarios").update({"ultimo_login": datetime.now().strftime("%Y-%m-%d %H:%M")}).eq("id", fila["id"]).execute()
        return fila
    return None

def obtener_usuarios():
    db = get_supabase()
    res = db.table("usuarios").select("id, nombre, correo, plan, pronosticos_hoy, fecha_reg, ultimo_login").order("fecha_reg", desc=True).execute()
    return pd.DataFrame(res.data)

def total_usuarios():
    db = get_supabase()
    res = db.table("usuarios").select("id", count="exact").execute()
    return res.count or 0

def cambiar_plan(usuario_id, nuevo_plan):
    db = get_supabase()
    db.table("usuarios").update({"plan": nuevo_plan, "pronosticos_hoy": 0}).eq("id", usuario_id).execute()

LIMITES = {"gratis": 3, "basic": 5, "pro": 999999}
WHATSAPP = "https://wa.me/593993299554?text=Hola,%20quiero%20suscribirme%20al%20plan%20de%20pronosticos"

def verificar_limite():
    uid  = st.session_state.get("usuario_id")
    plan = st.session_state.get("usuario_plan", "gratis")
    if uid == 0:
        return True
    hoy  = datetime.now().strftime("%Y-%m-%d")
    db   = get_supabase()
    res  = db.table("usuarios").select("pronosticos_hoy, fecha_ultimo_uso, plan").eq("id", uid).execute()
    if not res.data:
        return False
    datos = res.data[0]
    plan  = datos.get("plan", "gratis")
    st.session_state["usuario_plan"] = plan
    limite = LIMITES.get(plan, 3)
    if datos.get("fecha_ultimo_uso") != hoy:
        db.table("usuarios").update({"pronosticos_hoy": 0, "fecha_ultimo_uso": hoy}).eq("id", uid).execute()
        return True
    usado = datos.get("pronosticos_hoy", 0)
    return usado < limite

def registrar_pronostico():
    uid = st.session_state.get("usuario_id")
    if uid == 0:
        return
    hoy = datetime.now().strftime("%Y-%m-%d")
    db  = get_supabase()
    res = db.table("usuarios").select("pronosticos_hoy, fecha_ultimo_uso").eq("id", uid).execute()
    if res.data:
        datos = res.data[0]
        if datos.get("fecha_ultimo_uso") != hoy:
            db.table("usuarios").update({"pronosticos_hoy": 1, "fecha_ultimo_uso": hoy}).eq("id", uid).execute()
        else:
            nuevo = (datos.get("pronosticos_hoy") or 0) + 1
            db.table("usuarios").update({"pronosticos_hoy": nuevo}).eq("id", uid).execute()

# ================================================================
# FASE 1 — REGISTRO DE PRONOSTICOS Y RENDIMIENTO
# Flag: poner en False para desactivar sin cambiar nada mas
# ================================================================
REGISTRO_PRONOSTICOS_ACTIVO = True

# ================================================================
# CAPA B — VALIDACION CON IA (Claude)
# Flag: poner en False para desactivar sin cambiar nada mas
# ================================================================
VALIDACION_IA_ACTIVA = True
ELO_DESCONOCIDO = 1650.0  # valor que asigna buscar_elo() cuando no encuentra el equipo

def validar_con_ia(local, visitante, liga, elo_l, elo_v, p_local, p_empate, p_visitante,
                   p_over25, p_btts):
    if not VALIDACION_IA_ACTIVA:
        return None
    try:
        api_key = st.secrets.get("ANTHROPIC_API_KEY", "")
        if not api_key:
            return None
    except Exception:
        return None

    # Cache por partido en session_state para no llamar dos veces
    cache_key = f"ia_{local}_{visitante}_{liga}"
    if cache_key in st.session_state:
        return st.session_state[cache_key]

    local_conocido  = abs(elo_l - ELO_DESCONOCIDO) > 1
    visit_conocido  = abs(elo_v - ELO_DESCONOCIDO) > 1

    prompt = f"""Eres un validador estadistico de pronosticos de futbol. Tu unico rol es revisar la consistencia del modelo hibrido (Elo + Dixon-Coles) y emitir alertas cuando algo es sospechoso. NO tienes acceso a datos de lesiones, alineaciones ni noticias — si no tienes esa informacion, declaralo como "sin datos" y no especules.

DATOS DEL PARTIDO:
- Local: {local} (Elo={int(elo_l)}, {"en base de datos" if local_conocido else "EQUIPO DESCONOCIDO - Elo asignado por defecto"})
- Visitante: {visitante} (Elo={int(elo_v)}, {"en base de datos" if visit_conocido else "EQUIPO DESCONOCIDO - Elo asignado por defecto"})
- Liga: {liga}
- P(Local gana): {p_local*100:.1f}%
- P(Empate): {p_empate*100:.1f}%
- P(Visitante gana): {p_visitante*100:.1f}%
- P(Mas de 2.5 goles): {p_over25*100:.1f}%
- P(Ambos marcan): {p_btts*100:.1f}%

INSTRUCCIONES:
1. Revisa si las probabilidades son consistentes con los Elo dados.
2. Si alguno de los equipos es DESCONOCIDO, eso es una alerta importante — el modelo usa un Elo por defecto que puede no reflejar la realidad.
3. El ajuste_sugerido debe ser entre -0.05 y +0.05 (porcentaje sobre p_local). Si no hay razon para ajustar, pon 0.0.
4. Se muy conservador: solo ajusta si hay inconsistencia clara en los datos del modelo.

Responde UNICAMENTE con este JSON (sin texto adicional):
{{
  "confianza": "alta|media|baja",
  "alertas": ["alerta 1", "alerta 2"],
  "ajuste_sugerido": 0.0,
  "justificacion": "texto breve en espanol"
}}"""

    try:
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=api_key)
        msg = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=400,
            timeout=8,
            messages=[{"role": "user", "content": prompt}]
        )
        texto = msg.content[0].text.strip()
        import json as _json
        # Extraer JSON aunque venga con texto alrededor
        inicio = texto.find("{")
        fin    = texto.rfind("}") + 1
        resultado = _json.loads(texto[inicio:fin])
        # Validar y limitar ajuste a +-5pp
        ajuste = float(resultado.get("ajuste_sugerido", 0.0))
        resultado["ajuste_sugerido"] = max(-0.05, min(0.05, ajuste))
        st.session_state[cache_key] = resultado
        return resultado
    except Exception:
        st.session_state[cache_key] = None
        return None

def guardar_pronostico_detalle(local, visitante, liga, p_local, p_empate, p_visitante,
                                p_over25, p_btts, peso_elo, match_id_api=None):
    if not REGISTRO_PRONOSTICOS_ACTIVO:
        return
    try:
        uid = st.session_state.get("usuario_id")
        pred = "LOCAL" if p_local >= p_empate and p_local >= p_visitante else (
               "EMPATE" if p_empate >= p_visitante else "VISITANTE")
        hoy = datetime.now().strftime("%Y-%m-%d")
        db = get_supabase()
        db.table("pronosticos").insert({
            "usuario_id":  uid,
            "local":       local,
            "visitante":   visitante,
            "liga":        liga,
            "fecha":       hoy,
            "p_local":     round(p_local, 4),
            "p_empate":    round(p_empate, 4),
            "p_visitante": round(p_visitante, 4),
            "p_over25":    round(p_over25, 4) if p_over25 is not None else None,
            "p_btts":      round(p_btts, 4) if p_btts is not None else None,
            "peso_elo":    round(peso_elo, 2),
            "prediccion":  pred,
            "match_id_api": match_id_api,
        }).execute()
    except Exception:
        pass  # nunca bloquear la app por fallo de registro

def _traducir_resultado_api(ganador_codigo, es_local):
    if ganador_codigo == "HOME_TEAM":
        return "LOCAL"
    if ganador_codigo == "AWAY_TEAM":
        return "VISITANTE"
    if ganador_codigo == "DRAW":
        return "EMPATE"
    return None

def actualizar_resultados_pendientes():
    if not REGISTRO_PRONOSTICOS_ACTIVO:
        return 0, 0
    try:
        api_key = st.secrets.get("FOOTBALL_API_KEY", "")
        if not api_key:
            return 0, 0
        db = get_supabase()
        from datetime import timedelta
        ayer = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        # Buscar pronosticos de los ultimos 7 dias sin resultado real
        res = db.table("pronosticos").select("id, fecha, match_id_api, prediccion").is_("resultado_real", "null").gte("fecha", (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")).execute()
        pendientes = res.data or []
        actualizados = 0
        fallidos = 0
        ids_fecha = {}
        for p in pendientes:
            ids_fecha.setdefault(p["fecha"], []).append(p)
        import requests as req
        for fecha, partidos in ids_fecha.items():
            try:
                url = f"https://api.football-data.org/v4/matches?date={fecha}"
                resp = req.get(url, headers={"X-Auth-Token": api_key}, timeout=10, verify=False)
                if resp.status_code != 200:
                    fallidos += len(partidos)
                    continue
                matches = resp.json().get("matches", [])
                match_por_id = {m["id"]: m for m in matches if m.get("status") == "FINISHED"}
                for p in partidos:
                    mid = p.get("match_id_api")
                    if mid and mid in match_por_id:
                        m = match_por_id[mid]
                        ganador = m.get("score", {}).get("winner")
                        resultado = _traducir_resultado_api(ganador, True)
                        if resultado:
                            correcto = resultado == p["prediccion"]
                            db.table("pronosticos").update({
                                "resultado_real": resultado,
                                "correcto": correcto,
                            }).eq("id", p["id"]).execute()
                            actualizados += 1
                    else:
                        fallidos += 1
            except Exception:
                fallidos += len(partidos)
        return actualizados, fallidos
    except Exception:
        return 0, 0

def obtener_metricas_rendimiento():
    if not REGISTRO_PRONOSTICOS_ACTIVO:
        return None
    try:
        db = get_supabase()
        res = db.table("pronosticos").select(
            "prediccion, resultado_real, correcto, p_local, p_empate, p_visitante, fecha, liga"
        ).not_.is_("resultado_real", "null").order("fecha", desc=False).execute()
        return res.data or []
    except Exception:
        return []

# ================================================================
# CREDENCIALES DE ADMIN (cambiar antes de desplegar)
# ================================================================
ADMIN_CORREO   = "admin@pronosticos.com"
ADMIN_PASSWORD = "Admin2026!"

# ================================================================
# CONFIGURACION
# ================================================================
st.set_page_config(page_title="Proyecto Final - Modelo Hibrido", layout="wide")

# ----- TEMA OSCURO + DORADO -----
st.markdown(
    """
    <style>
    .stApp { background-color: #0E1A2B; color: #FFFFFF; }
    section[data-testid="stSidebar"] { background-color: #16263D; }
    h1, h2, h3, h4, h5, h6 { color: #F5C518 !important; }
    .stApp label, .stApp p, .stMarkdown { color: #FFFFFF !important; }
    .stButton button, .stFormSubmitButton button {
        background-color: #F5C518 !important; color: #0E1A2B !important;
        font-weight: bold !important; border: none !important; width: 100% !important;
        border-radius: 8px !important; font-size: 16px !important;
        padding: 10px !important; cursor: pointer !important;
    }
    .stButton button:hover, .stFormSubmitButton button:hover {
        background-color: #d4a800 !important; color: #0E1A2B !important;
    }
    .stLinkButton a {
        background-color: #25D366 !important; color: #FFFFFF !important;
        font-weight: bold !important; border-radius: 8px !important;
        padding: 10px 20px !important; text-decoration: none !important;
        display: block !important; text-align: center !important;
    }
    input, textarea { color: #0E1A2B !important; }
    [data-baseweb="select"] * { color: #0E1A2B !important; }
    [data-testid="stMetric"] {
        background-color: #16263D; border: 1px solid #F5C518;
        border-radius: 8px; padding: 12px;
    }
    [data-testid="stMetricValue"] { color: #F5C518 !important; }
    [data-testid="stMetricLabel"] { color: #FFFFFF !important; }
    </style>
    """,
    unsafe_allow_html=True,
)

# ================================================================
# HEADER: titulo izquierda | auth derecha
# ================================================================
if "usuario_id"     not in st.session_state: st.session_state.usuario_id     = None
if "usuario_nom"    not in st.session_state: st.session_state.usuario_nom    = None
if "usuario_plan"   not in st.session_state: st.session_state.usuario_plan   = "gratis"
if "es_admin"       not in st.session_state: st.session_state.es_admin       = False
if "vista_auth"     not in st.session_state: st.session_state.vista_auth     = None
if "modulo_activo"  not in st.session_state: st.session_state.modulo_activo  = None

# ================================================================
# PORTADA PRINCIPAL
# ================================================================
if st.session_state.usuario_id is None:
    st.markdown("""
    <style>
    .si-card-left {
        background: rgba(10,30,60,0.85);
        border: 2px solid #39ff14;
        border-radius: 16px; padding: 22px 20px;
        box-shadow: 0 0 18px rgba(57,255,20,0.18);
        height: 100%;
    }
    .si-card-right {
        background: rgba(10,30,60,0.85);
        border: 2px solid #F5C518;
        border-radius: 16px; padding: 22px 20px;
        box-shadow: 0 0 18px rgba(245,197,24,0.18);
        position: relative; height: 100%;
    }
    .si-card-tag {
        font-size: 10px; font-weight: 800; letter-spacing: 0.15em;
        text-transform: uppercase; color: #39ff14;
        border: 1px solid #39ff14; border-radius: 4px;
        padding: 2px 7px; display: inline-block; margin-bottom: 8px;
    }
    .si-card-tag-gold {
        font-size: 10px; font-weight: 800; letter-spacing: 0.15em;
        text-transform: uppercase; color: #F5C518;
        border: 1px solid #F5C518; border-radius: 4px;
        padding: 2px 7px; display: inline-block; margin-bottom: 8px;
    }
    .si-card-title {
        font-size: 18px; font-weight: 900; color: #fff;
        text-transform: uppercase; letter-spacing: 0.04em;
        margin-bottom: 4px; line-height: 1.2;
    }
    .si-card-sub { font-size: 11px; color: #aab8d0; margin-bottom: 14px; line-height: 1.4; }
    .si-list { list-style: none; padding: 0; margin: 0; }
    .si-list li { font-size: 13px; color: #d0dcea; padding: 4px 0; line-height: 1.35; }
    .si-check-green { color: #39ff14; font-weight: 900; margin-right: 6px; }
    .si-check-gold  { color: #F5C518; font-weight: 900; margin-right: 6px; }
    .si-prox {
        display: inline-block; margin-bottom: 8px;
        background: #F5C518; color: #0a1628;
        font-size: 9px; font-weight: 900; letter-spacing: 0.1em;
        text-transform: uppercase; padding: 3px 8px; border-radius: 20px;
    }
    .si-badges {
        display: flex; justify-content: center; flex-wrap: wrap;
        gap: 10px; margin-top: 8px;
    }
    .si-badge {
        background: rgba(245,197,24,0.1);
        border: 1px solid rgba(245,197,24,0.3);
        border-radius: 30px; padding: 8px 16px;
        display: inline-flex; align-items: center; gap: 7px;
        font-size: 12px; color: #d0dcea; font-weight: 600;
    }
    </style>
    """, unsafe_allow_html=True)

    st.markdown("<h1 style='text-align:center;font-size:36px;font-weight:900;letter-spacing:0.08em;color:#F5C518;margin-bottom:4px'>SERVICIOS INTEGRADOS</h1>", unsafe_allow_html=True)
    st.markdown("<p style='text-align:center;color:#aab8d0;font-size:15px;margin-bottom:24px'>Todo en una sola plataforma</p>", unsafe_allow_html=True)

    col_l, col_mid, col_r = st.columns([10, 1, 10])

    with col_l:
        st.markdown("""
        <div class="si-card-left">
          <div class="si-card-tag">MODULO 1</div>
          <div class="si-card-title">FUTBOL 1, 2, 3...</div>
          <div class="si-card-sub">MODELO HIBRIDO DE PRONOSTICOS DEPORTIVOS</div>
          <ul class="si-list">
            <li><span class="si-check-green">&#10003;</span> Elo &middot; Dixon-Coles (Poisson)</li>
            <li><span class="si-check-green">&#10003;</span> Ensamblado</li>
            <li><span class="si-check-green">&#10003;</span> Precision impulsada por IA</li>
            <li><span class="si-check-green">&#10003;</span> Cobertura global de ligas</li>
          </ul>
          <div style="text-align:center;margin-top:14px;font-size:36px">&#9917;</div>
        </div>
        """, unsafe_allow_html=True)

    with col_mid:
        st.markdown("<div style='display:flex;align-items:center;justify-content:center;height:100%;font-size:28px;font-weight:900;color:#F5C518;padding-top:80px;text-shadow:0 0 12px rgba(245,197,24,0.6)'>+</div>", unsafe_allow_html=True)

    with col_r:
        st.markdown("""
        <div class="si-card-right">
          <div class="si-prox">Proximamente</div>
          <br>
          <div class="si-card-tag-gold">MODULO 2</div>
          <div class="si-card-title">SERVICIOS PROFESIONALES</div>
          <div class="si-card-sub">Asesoria y soluciones con respaldo profesional</div>
          <ul class="si-list">
            <li><span class="si-check-gold">&#10003;</span> Consultoria especializada</li>
            <li><span class="si-check-gold">&#10003;</span> Analisis de datos</li>
            <li><span class="si-check-gold">&#10003;</span> Asesoria economica y financiera</li>
            <li><span class="si-check-gold">&#10003;</span> Soporte en proyectos</li>
          </ul>
          <div style="text-align:center;margin-top:14px">
            <svg width="48" height="48" viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg">
              <circle cx="24" cy="12" r="8" fill="#F5C518" opacity="0.9"/>
              <path d="M8 40c0-8.837 7.163-16 16-16s16 7.163 16 16" stroke="#F5C518" stroke-width="3" stroke-linecap="round" fill="none" opacity="0.7"/>
              <polyline points="30,30 36,22 42,26 46,16" stroke="#39ff14" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
              <circle cx="46" cy="16" r="2" fill="#39ff14"/>
            </svg>
          </div>
        </div>
        """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown("""
    <div class="si-badges">
      <div class="si-badge">&#128274; Confiable y Seguro</div>
      <div class="si-badge">&#9889; Acceso Rapido</div>
      <div class="si-badge">&#128202; Datos y Analisis</div>
      <div class="si-badge">&#127381; Soluciones Integrales</div>
    </div>
    """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)
    b1, b2, b3 = st.columns([2, 1, 1])
    with b2:
        if st.button("Inicia sesion", use_container_width=True, type="primary"):
            st.session_state.vista_auth = "login"
    with b3:
        if st.button("Registrarse", use_container_width=True):
            st.session_state.vista_auth = "registro"

    st.markdown("<p style='text-align:center;color:#7a8fa8;font-size:13px;margin-top:16px'>Deportes y <span style=\"color:#F5C518;font-weight:700\">conocimiento</span> en un solo lugar</p>", unsafe_allow_html=True)

else:
    # ============================================================
    # HUB DE MODULOS
    # ============================================================
    if st.session_state.modulo_activo is None:
        st.markdown("""
        <style>
        .hub-card {
            background: rgba(10,30,60,0.90);
            border-radius: 18px; padding: 32px 28px;
            cursor: pointer; transition: transform 0.15s, box-shadow 0.15s;
            height: 100%;
        }
        .hub-card-green { border: 2px solid #39ff14; box-shadow: 0 0 22px rgba(57,255,20,0.18); }
        .hub-card-gold  { border: 2px solid #F5C518; box-shadow: 0 0 22px rgba(245,197,24,0.18); }
        .hub-tag-green { font-size:10px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;
            color:#39ff14;border:1px solid #39ff14;border-radius:4px;padding:2px 8px;display:inline-block;margin-bottom:10px; }
        .hub-tag-gold  { font-size:10px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;
            color:#F5C518;border:1px solid #F5C518;border-radius:4px;padding:2px 8px;display:inline-block;margin-bottom:10px; }
        .hub-title { font-size:20px;font-weight:900;color:#fff;text-transform:uppercase;
            letter-spacing:0.05em;margin-bottom:6px;line-height:1.2; }
        .hub-sub   { font-size:12px;color:#aab8d0;margin-bottom:16px;line-height:1.5; }
        .hub-list  { list-style:none;padding:0;margin:0; }
        .hub-list li { font-size:13px;color:#d0dcea;padding:4px 0; }
        .hub-prox  { display:inline-block;background:#F5C518;color:#0a1628;
            font-size:9px;font-weight:900;letter-spacing:0.1em;text-transform:uppercase;
            padding:3px 10px;border-radius:20px;margin-bottom:10px; }
        </style>
        """, unsafe_allow_html=True)

        nom = st.session_state.usuario_nom or "usuario"
        st.markdown(f"<h1 style='text-align:center;font-size:34px;font-weight:900;color:#F5C518;margin-bottom:2px'>SERVICIOS INTEGRADOS</h1>", unsafe_allow_html=True)
        st.markdown(f"<p style='text-align:center;color:#aab8d0;font-size:14px;margin-bottom:28px'>Bienvenido, <b style=\"color:#fff\">{nom}</b> &mdash; Selecciona un modulo</p>", unsafe_allow_html=True)

        hcol_l, hcol_mid, hcol_r = st.columns([10, 1, 10])

        with hcol_l:
            st.markdown("""
            <div class="hub-card hub-card-green">
              <div class="hub-tag-green">MODULO 1</div>
              <div class="hub-title">Pronosticos Deportivos</div>
              <div class="hub-sub">Modelo hibrido Elo &middot; Dixon-Coles &middot; IA</div>
              <ul class="hub-list">
                <li>&#9989; Cobertura global de ligas</li>
                <li>&#9989; Top 5 partidos del dia</li>
                <li>&#9989; Resumen ejecutivo automatico</li>
                <li>&#9989; Analisis 1X2, goles, corners</li>
              </ul>
              <div style="text-align:center;margin-top:18px;font-size:42px">&#9917;</div>
            </div>
            """, unsafe_allow_html=True)
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("Entrar al Modulo 1", use_container_width=True, key="hub_mod1"):
                st.session_state.modulo_activo = "pronosticos"
                st.rerun()

        with hcol_mid:
            st.markdown("<div style='display:flex;align-items:center;justify-content:center;height:100%;font-size:26px;font-weight:900;color:#F5C518;padding-top:80px'>+</div>", unsafe_allow_html=True)

        with hcol_r:
            st.markdown("""
            <div class="hub-card hub-card-gold">
              <div class="hub-prox">Proximamente</div><br>
              <div class="hub-tag-gold">MODULO 2</div>
              <div class="hub-title">Servicios Profesionales</div>
              <div class="hub-sub">Consultoria, analisis de datos y asesoria financiera</div>
              <ul class="hub-list">
                <li>&#10003; Consultoria especializada</li>
                <li>&#10003; Analisis de datos</li>
                <li>&#10003; Asesoria economica y financiera</li>
                <li>&#10003; Soporte en proyectos</li>
              </ul>
              <div style="text-align:center;margin-top:18px">
                <svg width="48" height="48" viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg">
                  <circle cx="24" cy="12" r="8" fill="#F5C518" opacity="0.9"/>
                  <path d="M8 40c0-8.837 7.163-16 16-16s16 7.163 16 16" stroke="#F5C518" stroke-width="3" stroke-linecap="round" fill="none" opacity="0.7"/>
                  <polyline points="30,30 36,22 42,26 46,16" stroke="#39ff14" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
                  <circle cx="46" cy="16" r="2" fill="#39ff14"/>
                </svg>
              </div>
            </div>
            """, unsafe_allow_html=True)
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("Ver Modulo 2", use_container_width=True, key="hub_mod2"):
                st.session_state.modulo_activo = "servicios"
                st.rerun()

        st.markdown("<br>", unsafe_allow_html=True)
        col_logout = st.columns([4, 1, 4])[1]
        with col_logout:
            if st.button("Cerrar sesion", key="hub_logout", use_container_width=True):
                st.session_state.usuario_id    = None
                st.session_state.usuario_nom   = None
                st.session_state.es_admin      = False
                st.session_state.vista_auth    = None
                st.session_state.modulo_activo = None
                st.rerun()
        st.stop()

    # ============================================================
    # MODULO 2 — SERVICIOS PROFESIONALES (placeholder)
    # ============================================================
    elif st.session_state.modulo_activo == "servicios":
        col_back2, col_title2, col_out2 = st.columns([2, 6, 2])
        with col_back2:
            if st.button("&#8592; Modulos", key="back_serv"):
                st.session_state.modulo_activo = None
                st.rerun()
        with col_title2:
            st.markdown("<h2 style='text-align:center;color:#F5C518;margin:0'>Servicios Profesionales</h2>", unsafe_allow_html=True)
        with col_out2:
            if st.button("Cerrar sesion", key="logout_serv"):
                st.session_state.usuario_id    = None
                st.session_state.usuario_nom   = None
                st.session_state.es_admin      = False
                st.session_state.vista_auth    = None
                st.session_state.modulo_activo = None
                st.rerun()

        st.markdown("<br>", unsafe_allow_html=True)
        st.markdown("""
        <div style='text-align:center;padding:60px 20px'>
          <svg width="72" height="72" viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg" style="margin-bottom:20px">
            <circle cx="24" cy="12" r="8" fill="#F5C518" opacity="0.9"/>
            <path d="M8 40c0-8.837 7.163-16 16-16s16 7.163 16 16" stroke="#F5C518" stroke-width="3" stroke-linecap="round" fill="none" opacity="0.7"/>
            <polyline points="30,30 36,22 42,26 46,16" stroke="#39ff14" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
            <circle cx="46" cy="16" r="2" fill="#39ff14"/>
          </svg>
          <h2 style='color:#F5C518;font-size:28px;margin-bottom:10px'>Modulo en construccion</h2>
          <p style='color:#aab8d0;font-size:16px;max-width:480px;margin:0 auto;line-height:1.7'>
            Muy pronto: consultoria especializada, analisis de datos,<br>
            asesoria economica y financiera, y soporte en proyectos.
          </p>
          <div style='margin-top:36px;display:flex;justify-content:center;gap:16px;flex-wrap:wrap'>
            <div style='background:rgba(245,197,24,0.1);border:1px solid rgba(245,197,24,0.3);border-radius:30px;padding:10px 20px;color:#d0dcea;font-size:13px;font-weight:600'>&#128200; Consultoria</div>
            <div style='background:rgba(245,197,24,0.1);border:1px solid rgba(245,197,24,0.3);border-radius:30px;padding:10px 20px;color:#d0dcea;font-size:13px;font-weight:600'>&#128202; Analisis de datos</div>
            <div style='background:rgba(245,197,24,0.1);border:1px solid rgba(245,197,24,0.3);border-radius:30px;padding:10px 20px;color:#d0dcea;font-size:13px;font-weight:600'>&#128181; Asesoria financiera</div>
          </div>
        </div>
        """, unsafe_allow_html=True)
        st.stop()

    # ============================================================
    # MODULO 1 — PRONOSTICOS DEPORTIVOS (header + todo el contenido actual)
    # ============================================================
    else:
        col_back1, col_titulo, col_auth = st.columns([2, 5, 2])
        with col_back1:
            if st.button("&#8592; Modulos", key="back_pron"):
                st.session_state.modulo_activo = None
                st.rerun()
        with col_titulo:
            st.markdown("### Futbol 1, 2, 3... - Modelo Hibrido de Pronosticos Deportivos")
            st.caption("Elo - Dixon-Coles (Poisson) - Ensamblado")
        with col_auth:
            st.markdown(f"**{st.session_state.usuario_nom}**")
            plan = st.session_state.get('usuario_plan', 'gratis')
            st.caption(f"Plan {plan.upper()}")
            if st.button("Cerrar sesion"):
                st.session_state.usuario_id    = None
                st.session_state.usuario_nom   = None
                st.session_state.es_admin      = False
                st.session_state.vista_auth    = None
                st.session_state.modulo_activo = None
                st.rerun()

# ================================================================
# PANEL DE LOGIN
# ================================================================
if st.session_state.vista_auth == "login" and st.session_state.usuario_id is None:
    st.markdown("---")
    st.markdown("### Iniciar sesion")
    with st.form("form_login"):
        correo_l   = st.text_input("Correo electronico")
        password_l = st.text_input("Contrasena", type="password")
        submit_l   = st.form_submit_button("Entrar")

    if submit_l:
        if correo_l == ADMIN_CORREO and password_l == ADMIN_PASSWORD:
            st.session_state.usuario_id    = 0
            st.session_state.usuario_nom   = "Administrador"
            st.session_state.es_admin      = True
            st.session_state.vista_auth    = None
            st.session_state.modulo_activo = None
            st.success("Bienvenido, Administrador.")
            st.rerun()
        else:
            fila = login_usuario(correo_l, password_l)
            if fila:
                st.session_state.usuario_id    = fila["id"]
                st.session_state.usuario_nom   = fila["nombre"]
                st.session_state.usuario_plan  = fila.get("plan", "gratis")
                st.session_state.es_admin      = False
                st.session_state.vista_auth    = None
                st.session_state.modulo_activo = None
                st.success(f"Bienvenido, {fila['nombre']}.")
                st.rerun()
            else:
                st.error("Correo o contrasena incorrectos.")
    st.stop()

# ================================================================
# PANEL DE REGISTRO
# ================================================================
if st.session_state.vista_auth == "registro" and st.session_state.usuario_id is None:
    st.markdown("---")
    st.markdown("### Crear cuenta")
    with st.form("form_registro"):
        nombre_r   = st.text_input("Nombre completo")
        correo_r   = st.text_input("Correo electronico")
        password_r = st.text_input("Contrasena", type="password")
        password_r2= st.text_input("Confirmar contrasena", type="password")
        submit_r   = st.form_submit_button("Registrarse")

    if submit_r:
        if not nombre_r or not correo_r or not password_r:
            st.error("Completa todos los campos.")
        elif not re.match(r"[^@]+@[^@]+\.[^@]+", correo_r):
            st.error("Correo invalido.")
        elif len(password_r) < 6:
            st.error("La contrasena debe tener al menos 6 caracteres.")
        elif password_r != password_r2:
            st.error("Las contrasenas no coinciden.")
        else:
            ok, msg = registrar_usuario(nombre_r, correo_r, password_r)
            if ok:
                st.success(msg + " Ya puedes iniciar sesion.")
                st.session_state.vista_auth = "login"
                st.rerun()
            else:
                st.error(msg)
    st.stop()

# ================================================================
# PANEL DE ADMINISTRADOR
# ================================================================
if st.session_state.es_admin:
    st.markdown("---")
    st.markdown("## Panel de Administrador")

    total = total_usuarios()
    df_u  = obtener_usuarios()

    m1, m2 = st.columns(2)
    m1.metric("Total de usuarios registrados", total)
    m2.metric("Ultimo registro",
              df_u["fecha_reg"].iloc[0] if not df_u.empty else "Sin registros")

    st.markdown("### Lista de usuarios y planes")
    if df_u.empty:
        st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>No hay usuarios registrados aun.</div>", unsafe_allow_html=True)
    else:
        for _, row in df_u.iterrows():
            c1, c2, c3, c4 = st.columns([3, 2, 2, 2])
            c1.write(f"**{row['nombre']}** — {row['correo']}")
            c2.write(f"Plan: `{row.get('plan','gratis')}`")
            c3.write(f"Usos hoy: {row.get('pronosticos_hoy', 0)}")
            nuevo_plan = c4.selectbox(
                "Cambiar",
                ["gratis", "basic", "pro"],
                index=["gratis","basic","pro"].index(row.get("plan","gratis")),
                key=f"plan_{row['id']}"
            )
            if nuevo_plan != row.get("plan", "gratis"):
                cambiar_plan(row["id"], nuevo_plan)
                st.success(f"Plan de {row['nombre']} cambiado a {nuevo_plan}")
                st.rerun()
            st.markdown("---")

    # --- SECCION RENDIMIENTO DEL MODELO (admin) ---
    st.markdown("## Rendimiento del Modelo")
    if REGISTRO_PRONOSTICOS_ACTIVO:
        col_act, col_res = st.columns([1, 3])
        with col_act:
            if st.button("Actualizar resultados reales", key="admin_actualizar"):
                with st.spinner("Consultando API de resultados..."):
                    ok, fail = actualizar_resultados_pendientes()
                st.success(f"Actualizados: {ok} | Sin match en API: {fail}")
        datos_rend = obtener_metricas_rendimiento()
        if not datos_rend:
            st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:12px 18px;color:#e8edf5;font-size:13px'>Aun no hay pronosticos con resultado real registrado. Los datos apareceran aqui conforme los partidos finalicen y se actualicen.</div>", unsafe_allow_html=True)
        else:
            import math as _math
            total_r = len(datos_rend)
            correctos = sum(1 for d in datos_rend if d.get("correcto"))
            accuracy = correctos / total_r if total_r else 0
            # Brier score 1X2
            brier = 0.0
            logloss = 0.0
            for d in datos_rend:
                res = d.get("resultado_real")
                y1 = 1 if res == "LOCAL" else 0
                y2 = 1 if res == "EMPATE" else 0
                y3 = 1 if res == "VISITANTE" else 0
                p1, p2, p3 = d["p_local"], d["p_empate"], d["p_visitante"]
                brier += (p1-y1)**2 + (p2-y2)**2 + (p3-y3)**2
                eps = 1e-9
                logloss -= y1*_math.log(p1+eps) + y2*_math.log(p2+eps) + y3*_math.log(p3+eps)
            brier /= total_r
            logloss /= total_r
            m1r, m2r, m3r, m4r = st.columns(4)
            m1r.metric("Pronosticos evaluados", total_r)
            m2r.metric("Accuracy 1X2", f"{accuracy*100:.1f}%")
            m3r.metric("Brier Score", f"{brier:.3f}", help="Menor es mejor. Referencia: modelo perfecto = 0, aleatorio ~0.67")
            m4r.metric("Log-Loss", f"{logloss:.3f}", help="Menor es mejor")
            # Tabla ultimos 20
            st.markdown("**Ultimos pronosticos con resultado:**")
            filas_rend = []
            for d in reversed(datos_rend[-20:]):
                filas_rend.append({
                    "Fecha": d["fecha"],
                    "Liga": d.get("liga",""),
                    "Prediccion": d["prediccion"],
                    "Resultado real": d["resultado_real"],
                    "Correcto": "SI" if d.get("correcto") else "NO",
                    "P(Local)": f"{d['p_local']*100:.1f}%",
                    "P(Empate)": f"{d['p_empate']*100:.1f}%",
                    "P(Visit)": f"{d['p_visitante']*100:.1f}%",
                })
            st.dataframe(pd.DataFrame(filas_rend), hide_index=True, use_container_width=True)
    else:
        st.caption("Registro desactivado (REGISTRO_PRONOSTICOS_ACTIVO = False).")
    st.stop()

# ================================================================
# ACCESO RESTRINGIDO
# ================================================================
if st.session_state.usuario_id is None:
    st.markdown("---")
    st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>Inicia sesion o registrate para acceder al pronosticador.</div>", unsafe_allow_html=True)
    st.stop()

# ================================================================
# APLICACION PRINCIPAL (solo usuarios autenticados)
# ================================================================

# ----- BASE DE EQUIPOS POR LIGA (Elo referencial) -----
LIGAS = {
    "LigaPro Ecuador": {
        "Independiente del Valle": 1720, "LDU Quito": 1700,
        "Barcelona SC": 1680, "Emelec": 1620, "Universidad Catolica": 1600,
        "Aucas": 1590, "Deportivo Cuenca": 1590, "Orense": 1580,
        "El Nacional": 1580, "Mushuc Runa": 1580, "Macara": 1570,
        "Libertad": 1570, "Tecnico Universitario": 1560, "Delfin": 1560,
        "Manta": 1550, "Imbabura": 1540, "Vinotinto": 1540,
    },
    "Premier League (Inglaterra)": {
        "Manchester City": 1950, "Arsenal": 1900, "Liverpool": 1900,
        "Chelsea": 1800, "Tottenham": 1790, "Manchester United": 1780,
        "Newcastle": 1770, "Aston Villa": 1760, "Brighton": 1720,
        "West Ham": 1700, "Crystal Palace": 1680, "Bournemouth": 1670,
        "Fulham": 1670, "Brentford": 1670, "Everton": 1650,
        "Nottingham Forest": 1640, "Wolves": 1640, "Leicester": 1620,
        "Ipswich": 1580, "Southampton": 1580,
    },
    "LaLiga (Espana)": {
        "Real Madrid": 1960, "Barcelona": 1910, "Atletico Madrid": 1850,
        "Athletic Bilbao": 1760, "Real Sociedad": 1740, "Villarreal": 1730,
        "Girona": 1730, "Real Betis": 1720, "Sevilla": 1700,
        "Valencia": 1690, "Osasuna": 1670, "Celta Vigo": 1660,
        "Mallorca": 1660, "Rayo Vallecano": 1650, "Getafe": 1650,
        "Las Palmas": 1630, "Espanyol": 1620, "Alaves": 1620,
        "Leganes": 1590, "Valladolid": 1580,
    },
    "Serie A (Italia)": {
        "Inter": 1900, "Napoli": 1850, "Atalanta": 1830, "Juventus": 1820,
        "Milan": 1800, "Roma": 1760, "Lazio": 1760, "Fiorentina": 1740,
        "Bologna": 1730, "Torino": 1680, "Udinese": 1660, "Genoa": 1650,
        "Como": 1640, "Verona": 1620, "Cagliari": 1620, "Lecce": 1610,
        "Empoli": 1610, "Parma": 1610, "Monza": 1600, "Venezia": 1590,
    },
    "Bundesliga (Alemania)": {
        "Bayern Munich": 1930, "Bayer Leverkusen": 1880,
        "Borussia Dortmund": 1820, "RB Leipzig": 1810, "Stuttgart": 1750,
        "Eintracht Frankfurt": 1740, "Freiburg": 1700, "Mainz": 1680,
        "Werder Bremen": 1670, "Borussia Monchengladbach": 1670,
        "Wolfsburg": 1670, "Augsburg": 1650, "Hoffenheim": 1650,
        "Union Berlin": 1650, "Heidenheim": 1620, "St Pauli": 1610,
        "Bochum": 1580, "Holstein Kiel": 1570,
    },
    "Ligue 1 (Francia)": {
        "PSG": 1920, "Monaco": 1780, "Marseille": 1770, "Lille": 1760,
        "Nice": 1730, "Lyon": 1730, "Lens": 1720, "Rennes": 1700,
        "Brest": 1690, "Strasbourg": 1660, "Toulouse": 1660,
        "Reims": 1650, "Nantes": 1630, "Auxerre": 1620, "Le Havre": 1610,
        "Angers": 1600, "Montpellier": 1600, "Saint-Etienne": 1600,
    },
    "Liga MX (Mexico)": {
        "America": 1780, "Monterrey": 1770, "Tigres UANL": 1760,
        "Cruz Azul": 1740, "Toluca": 1720, "Pachuca": 1700,
        "Guadalajara": 1700, "Leon": 1690, "Pumas UNAM": 1680,
        "Atlas": 1650, "Santos Laguna": 1640, "Tijuana": 1640,
        "San Luis": 1630, "Necaxa": 1630, "Juarez": 1620,
        "Puebla": 1620, "Mazatlan": 1610, "Queretaro": 1600,
    },
    "Brasileirao (Brasil)": {
        "Palmeiras": 1830, "Botafogo": 1820, "Flamengo": 1820,
        "Atletico Mineiro": 1760, "Internacional": 1750, "Sao Paulo": 1740,
        "Fortaleza": 1740, "Cruzeiro": 1720, "Bahia": 1700,
        "Gremio": 1700, "Corinthians": 1690, "Fluminense": 1690,
        "Bragantino": 1680, "Athletico Paranaense": 1680,
        "Vasco da Gama": 1670, "Juventude": 1620, "Vitoria": 1620,
        "Criciuma": 1610,
    },
    "Liga Argentina": {
        "River Plate": 1820, "Boca Juniors": 1780, "Racing Club": 1760,
        "Velez Sarsfield": 1740, "Estudiantes": 1720, "Talleres": 1720,
        "San Lorenzo": 1700, "Independiente": 1690, "Argentinos Juniors": 1690,
        "Huracan": 1680, "Lanus": 1670, "Defensa y Justicia": 1670,
        "Rosario Central": 1670, "Newells": 1650, "Gimnasia LP": 1640,
        "Banfield": 1640,
    },
    "Liga Colombiana": {
        "Atletico Nacional": 1760, "America de Cali": 1720, "Junior": 1710,
        "Millonarios": 1710, "Deportivo Cali": 1690, "Santa Fe": 1680,
        "Once Caldas": 1670, "Deportes Tolima": 1680, "Pereira": 1660,
        "La Equidad": 1650, "Envigado": 1640, "Boyaca Chico": 1620,
        "Alianza Petrolera": 1620, "Jaguares de Cordoba": 1610,
        "Deportivo Pasto": 1610, "Rionegro Aguilas": 1600,
        "Independiente Medellin": 1700, "Bucaramanga": 1650,
    },
    "Liga Chilena": {
        "Colo-Colo": 1770, "Universidad de Chile": 1720, "Universidad Catolica": 1700,
        "Huachipato": 1660, "Cobresal": 1650, "Everton de Vina": 1640,
        "O Higgins": 1640, "Cobreloa": 1630, "Palestino": 1630,
        "Audax Italiano": 1620, "Union Espanola": 1620, "Curico Unido": 1610,
        "Deportes Iquique": 1610, "La Serena": 1600, "Nublense": 1600,
        "Santiago Wanderers": 1590, "Magallanes": 1610, "San Luis": 1590,
    },
    "Liga Peruana": {
        "Universitario": 1740, "Alianza Lima": 1720, "Sporting Cristal": 1700,
        "FBC Melgar": 1680, "Cienciano": 1660, "Cesar Vallejo": 1650,
        "Cusco FC": 1640, "Deportivo Municipal": 1630, "Ayacucho FC": 1620,
        "Comerciantes Unidos": 1610, "Sport Huancayo": 1620,
        "Alianza Atletico": 1600, "Union Comercio": 1590, "ADT": 1610,
        "Carlos Mannucci": 1600, "Los Chankas": 1590,
    },
    "Liga Venezolana": {
        "Caracas FC": 1720, "Deportivo Tachira": 1700, "Monagas": 1690,
        "Zamora FC": 1680, "Metropolitanos": 1660, "Estudiantes de Merida": 1650,
        "Academia Puerto Cabello": 1640, "Deportivo La Guaira": 1640,
        "Mineros de Guayana": 1630, "Hermanos Colmenarez": 1620,
        "Deportivo Lara": 1650, "Carabobo": 1620, "Rayo Zuliano": 1610,
        "Portuguesa": 1600, "LALA FC": 1590,
    },
    "Copa Libertadores": {
        "Flamengo": 1830, "River Plate": 1820, "Palmeiras": 1830,
        "Boca Juniors": 1780, "Atletico Mineiro": 1760, "Fluminense": 1700,
        "Racing Club": 1760, "Botafogo": 1820, "Penarol": 1740,
        "Nacional Uruguay": 1720, "LDU Quito": 1700, "Independiente del Valle": 1720,
        "Olimpia": 1680, "Cerro Porteno": 1680, "Libertad Paraguay": 1660,
        "Bolivar": 1660, "The Strongest": 1640, "Universitario": 1700,
        "Alianza Lima": 1680, "Atletico Nacional": 1740, "Junior": 1680,
        "Colo-Colo": 1740, "Universidad de Chile": 1690, "Deportes Tolima": 1660,
        "Caracas FC": 1660, "Deportivo Tachira": 1660, "Millonarios": 1680,
        "America de Cali": 1690, "San Lorenzo": 1680, "Talleres": 1700,
        "Estudiantes": 1720, "Defensa y Justicia": 1660,
    },
    "Copa Sudamericana": {
        "Flamengo": 1830, "River Plate": 1820, "Boca Juniors": 1780,
        "Huracan": 1680, "Lanus": 1670, "Racing Club": 1760,
        "Cruzeiro": 1720, "Sao Paulo": 1740, "Corinthians": 1690,
        "Nacional Uruguay": 1720, "Penarol": 1740, "Defensa y Justicia": 1670,
        "Athletico Paranaense": 1680, "Fortaleza": 1740, "Gremio": 1700,
        "Deportes Tolima": 1680, "LDU Quito": 1700, "Independiente del Valle": 1720,
        "Barcelona SC": 1660, "Emelec": 1620, "Aucas": 1590,
        "Olimpia": 1680, "Cerro Porteno": 1680, "Deportivo Cali": 1660,
        "Junior": 1680, "Atletico Nacional": 1740, "Bolivar": 1660,
        "Colo-Colo": 1740, "Huachipato": 1640, "Universitario": 1700,
    },
    "MLS (Estados Unidos)": {
        "Inter Miami": 1750, "LA Galaxy": 1720, "Seattle Sounders": 1710,
        "New England Revolution": 1690, "NYCFC": 1680, "Portland Timbers": 1680,
        "Columbus Crew": 1690, "Philadelphia Union": 1680, "Atlanta United": 1670,
        "FC Dallas": 1660, "Nashville SC": 1660, "St Louis City": 1640,
        "Real Salt Lake": 1650, "Austin FC": 1650, "San Jose Earthquakes": 1630,
        "Colorado Rapids": 1630, "Toronto FC": 1620, "CF Montreal": 1630,
        "Vancouver Whitecaps": 1640, "Minnesota United": 1640,
        "Orlando City": 1650, "DC United": 1620, "New York Red Bulls": 1660,
        "Houston Dynamo": 1640, "Sporting Kansas City": 1630,
        "Chicago Fire": 1610, "FC Cincinnati": 1670, "Cruz Azul FC": 1620,
    },
    "Liga Portuguesa": {
        "Benfica": 1830, "Porto": 1820, "Sporting CP": 1810,
        "Braga": 1730, "Vitoria Guimaraes": 1680, "Moreirense": 1650,
        "Rio Ave": 1640, "Famalicao": 1630, "Boavista": 1630,
        "Estoril": 1620, "Arouca": 1620, "Casa Pia": 1610,
        "Gil Vicente": 1610, "Vizela": 1600, "Chaves": 1590,
        "Farense": 1590, "Portimonense": 1600, "Nacional": 1580,
    },
    "Eredivisie (Holanda)": {
        "Ajax": 1800, "PSV Eindhoven": 1820, "Feyenoord": 1800,
        "AZ Alkmaar": 1730, "Utrecht": 1700, "Twente": 1710,
        "Vitesse": 1660, "Heerenveen": 1660, "Groningen": 1640,
        "Sparta Rotterdam": 1640, "NEC Nijmegen": 1630, "Almere City": 1620,
        "RKC Waalwijk": 1620, "Fortuna Sittard": 1610, "Excelsior": 1600,
        "PEC Zwolle": 1600, "Go Ahead Eagles": 1620, "Heracles": 1620,
    },
    "Liga Belga": {
        "Club Brugge": 1790, "Anderlecht": 1760, "Union SG": 1750,
        "Genk": 1730, "Gent": 1720, "Standard Lieja": 1690,
        "Antwerp": 1700, "Cercle Brugge": 1680, "Mechelen": 1660,
        "Westerlo": 1650, "Sint-Truiden": 1640, "Kortrijk": 1630,
        "Eupen": 1620, "Charleroi": 1660, "OH Leuven": 1640,
        "Beerschot": 1620, "Oud-Heverlee Leuven": 1630,
    },
    "Liga Turca": {
        "Galatasaray": 1820, "Fenerbahce": 1800, "Besiktas": 1770,
        "Trabzonspor": 1740, "Basaksehir": 1730, "Sivasspor": 1690,
        "Alanyaspor": 1680, "Konyaspor": 1670, "Kayserispor": 1660,
        "Antalyaspor": 1660, "Kasimpasa": 1650, "Rizespor": 1640,
        "Gaziantep": 1640, "Hatayspor": 1630, "Ankaragucu": 1630,
        "Istanbulspor": 1610, "Pendikspor": 1610, "Samsunspor": 1640,
    },
    "Liga Griega": {
        "Olimpiakos": 1780, "PAOK": 1760, "AEK Atenas": 1740,
        "Panathinaikos": 1720, "Aris": 1680, "OFI Creta": 1650,
        "Volos": 1640, "Panserraikos": 1620, "Levadiakos": 1610,
        "Asteras Tripolis": 1630, "Atromitos": 1640, "Panaitolikos": 1630,
        "Ionikos": 1620, "Giannina": 1610,
    },
    "Liga Escocesa": {
        "Celtic": 1810, "Rangers": 1800, "Hearts": 1700,
        "Hibernian": 1690, "Aberdeen": 1680, "Motherwell": 1660,
        "Dundee United": 1650, "Livingston": 1640, "St Mirren": 1640,
        "Ross County": 1630, "Kilmarnock": 1650, "St Johnstone": 1630,
        "Dundee FC": 1630, "Inverness": 1610,
    },
    "Liga Austriaca": {
        "Red Bull Salzburg": 1800, "Sturm Graz": 1750, "Rapid Vienna": 1720,
        "Austria Vienna": 1710, "LASK": 1700, "Wolfsberg": 1680,
        "Rheindorf Altach": 1650, "Blau-Weiss Linz": 1640,
        "WSG Tirol": 1640, "Hartberg": 1640, "Klagenfurt": 1630,
        "Austria Lustenau": 1620,
    },
    "Liga Suiza": {
        "Young Boys": 1760, "Basel": 1730, "Servette": 1710,
        "FC Zurich": 1700, "Luzern": 1680, "St Gallen": 1680,
        "Lugano": 1660, "Grasshoppers": 1650, "Winterthur": 1640,
        "Sion": 1640, "Yverdon": 1630, "FC Stade Lausanne": 1620,
    },
    "Liga Holandesa B (Eerste Divisie)": {
        "NAC Breda": 1660, "Willem II": 1650, "FC Volendam": 1640,
        "Roda JC": 1630, "MVV Maastricht": 1620, "De Graafschap": 1620,
        "Dordrecht": 1610, "Eindhoven": 1610, "FC Den Bosch": 1600,
    },
    "Liga Danesa": {
        "FC Copenhagen": 1760, "FC Midtjylland": 1740, "Brondby": 1720,
        "FC Nordsjaelland": 1700, "AGF Aarhus": 1680, "OB Odense": 1670,
        "Randers": 1660, "Viborg": 1660, "AaB Aalborg": 1650,
        "FC Fredericia": 1630, "Hvidovre": 1620, "Silkeborg": 1670,
    },
    "Liga Noruega": {
        "Bodo Glimt": 1750, "Molde": 1730, "Rosenborg": 1710,
        "Brann": 1700, "Viking": 1690, "Stabaek": 1660,
        "Sarpsborg 08": 1650, "Haugesund": 1640, "Valerenga": 1680,
        "Kristiansund": 1630, "Odd": 1660, "HamKam": 1620,
        "Lillestrom": 1660, "Tromso": 1640,
    },
    "Liga Sueca": {
        "Malmo FF": 1750, "Hammarby": 1720, "AIK": 1710,
        "Djurgarden": 1710, "IFK Gothenburg": 1700, "Hacken": 1700,
        "Norrkoping": 1680, "Kalmar": 1660, "Sirius": 1650,
        "Elfsborg": 1680, "Vasteras": 1620, "Halmstad": 1630,
        "Mjallby": 1640, "Orebro": 1620,
    },
    "Liga Polaca": {
        "Legia Varsovia": 1740, "Lech Poznan": 1720, "Raków Czestochowa": 1710,
        "Wisla Krakow": 1680, "Jagiellonia Bialystok": 1680, "Pogon Szczecin": 1690,
        "Slask Wroclaw": 1660, "Cracovia": 1650, "Zagłebie Lubin": 1640,
        "Korona Kielce": 1630, "Piast Gliwice": 1650, "Warta Poznan": 1630,
        "Gornik Zabrze": 1640, "GKS Katowice": 1620, "Ruch Chorzow": 1620,
        "Stal Mielec": 1620,
    },
    "Liga Checa": {
        "Slavia Praga": 1760, "Sparta Praga": 1750, "Viktoria Plzen": 1720,
        "Banik Ostrava": 1680, "Mlada Boleslav": 1660, "Jablonec": 1650,
        "Slovacko": 1640, "Hradec Kralove": 1630, "Bohemians 1905": 1630,
        "Zlín": 1620, "Liberec": 1640, "Sigma Olomouc": 1640,
        "Teplice": 1620, "FK Pardubice": 1620,
    },
    "Liga Rumana": {
        "FCSB": 1720, "CFR Cluj": 1710, "Universitatea Craiova": 1690,
        "Rapid Bucarest": 1680, "Farul Constanta": 1680, "Sepsi OSK": 1660,
        "Petrolul Ploiesti": 1650, "Hermannstadt": 1640, "FC Botosani": 1630,
        "Poli Iasi": 1630, "FC Voluntari": 1620, "UTA Arad": 1620,
        "Chindia Targoviste": 1610, "Otelul Galati": 1620,
    },
    "Liga Croata": {
        "Dinamo Zagreb": 1760, "Hajduk Split": 1730, "Rijeka": 1700,
        "Osijek": 1680, "Sibenik": 1640, "Gorica": 1630,
        "Lokomotiva Zagreb": 1640, "Varazdin": 1620, "Istra": 1620,
        "Slaven Belupo": 1620,
    },
    "Liga Serbia": {
        "Crvena zvezda": 1790, "Partizan": 1760, "Vojvodina": 1690,
        "Cukaricki": 1670, "Radnicki Nis": 1660, "FK TSC": 1660,
        "Spartak Subotica": 1650, "Mladost Lucani": 1640,
        "Napredak": 1630, "Kolubara": 1620,
    },
    "Liga Uruguaya": {
        "Penarol": 1780, "Nacional": 1760, "River Plate Uruguay": 1700,
        "Defensor Sporting": 1690, "Danubio": 1680, "Rentistas": 1660,
        "Boston River": 1650, "Plaza Colonia": 1640, "Fenix": 1650,
        "Liverpool Montevideo": 1640, "Wanderers": 1640, "Rampla Juniors": 1620,
        "Miramar Misiones": 1610, "Racing Club Uruguay": 1630,
        "Cerrito": 1610, "Deportivo Maldonado": 1610,
    },
    "Liga Paraguaya": {
        "Olimpia": 1740, "Cerro Porteno": 1730, "Libertad": 1720,
        "Tacuary": 1680, "Sportivo Luqueno": 1670, "Guarani": 1670,
        "Sol de America": 1660, "12 de Octubre": 1650,
        "Sportivo Trinidense": 1650, "General Caballero": 1640,
        "Nacional Asuncion": 1640, "River Plate Paraguay": 1630,
        "Resistencia": 1620, "2 de Mayo": 1620,
    },
    "Liga Boliviana": {
        "Bolivar": 1710, "The Strongest": 1700, "Wilstermann": 1680,
        "Royal Pari": 1660, "Oriente Petrolero": 1660, "Blooming": 1650,
        "Always Ready": 1680, "Guabira": 1640, "Nacional Potosi": 1630,
        "Independiente Petrolero": 1630, "Aurora": 1640,
        "Real Tomayapo": 1620, "San Antonio Bulo Bulo": 1610,
    },
    "Liga Costarricense": {
        "Deportivo Saprissa": 1720, "Liga Deportiva Alajuelense": 1710,
        "Herediano": 1700, "Cartagines": 1670, "Santos de Guapiles": 1650,
        "Liberia Mia": 1640, "Municipal Perez Zeledon": 1640,
        "AD Guanacasteca": 1630, "Sporting FC": 1630,
        "CS Uruguay de Coronado": 1620,
    },
    "Liga Guatemalteca": {
        "Comunicaciones": 1730, "Municipal": 1720, "Deportivo Mixco": 1670,
        "Antigua GFC": 1660, "Xelaju MC": 1660, "Coban Imperial": 1650,
        "CSD Achuapa": 1640, "Deportivo Guastatoya": 1650,
        "Malacateco": 1630, "CD Iztapa": 1620,
    },
    "Liga Hondurena": {
        "Olimpia": 1730, "Real Espana": 1710, "Motagua": 1720,
        "Marathón": 1700, "Vida": 1660, "Platense": 1660,
        "Victoria": 1650, "Real de Minas": 1640,
        "Honduras Progreso": 1630, "Lobos UPNFM": 1640,
        "UPNFM": 1630, "Independiente": 1620,
    },
    "Liga Salvadorena": {
        "Alianza": 1700, "FAS": 1690, "Aguila": 1690,
        "Municipal Limeno": 1660, "AD Isidro Metapan": 1660,
        "Once Deportivo": 1650, "Jocoro FC": 1640,
        "CD Luis Angel Firpo": 1640, "CD Platense": 1630,
        "Pasaquina": 1620,
    },
    "Copa Mundial 2026": {
        "Qatar": 1590, "Ecuador": 1620, "Senegal": 1700, "Paises Bajos": 1780,
        "Inglaterra": 1820, "Iran": 1640, "EE.UU.": 1700, "Gales": 1660,
        "Argentina": 1845, "Arabia Saudita": 1620, "Mexico": 1710, "Polonia": 1680,
        "Francia": 1840, "Australia": 1650, "Dinamarca": 1730, "Tunez": 1620,
        "Espana": 1810, "Costa Rica": 1600, "Alemania": 1790, "Japon": 1700,
        "Belgica": 1780, "Canada": 1660, "Marruecos": 1710, "Croacia": 1760,
        "Brasil": 1850, "Serbia": 1680, "Suiza": 1720, "Camerun": 1610,
        "Portugal": 1800, "Ghana": 1600, "Uruguay": 1740, "Corea del Sur": 1680,
    },
}

EQUIPOS_MUNDIAL_2026 = {
    "A": [
        {"pais": "Mexico",               "iso": "MEX", "conf": "CONCACAF", "anfitrion": True},
        {"pais": "Sudafrica",            "iso": "RSA", "conf": "CAF"},
        {"pais": "Corea del Sur",        "iso": "KOR", "conf": "AFC"},
        {"pais": "Chequia",              "iso": "CZE", "conf": "UEFA"},
    ],
    "B": [
        {"pais": "Canada",               "iso": "CAN", "conf": "CONCACAF", "anfitrion": True},
        {"pais": "Suiza",                "iso": "SUI", "conf": "UEFA"},
        {"pais": "Qatar",                "iso": "QAT", "conf": "AFC"},
        {"pais": "Bosnia y Herzegovina", "iso": "BIH", "conf": "UEFA"},
    ],
    "C": [
        {"pais": "Brasil",               "iso": "BRA", "conf": "CONMEBOL"},
        {"pais": "Marruecos",            "iso": "MAR", "conf": "CAF"},
        {"pais": "Haiti",                "iso": "HAI", "conf": "CONCACAF"},
        {"pais": "Escocia",              "iso": "SCO", "conf": "UEFA"},
    ],
    "D": [
        {"pais": "Estados Unidos",       "iso": "USA", "conf": "CONCACAF", "anfitrion": True},
        {"pais": "Paraguay",             "iso": "PAR", "conf": "CONMEBOL"},
        {"pais": "Australia",            "iso": "AUS", "conf": "AFC"},
        {"pais": "Turquia",              "iso": "TUR", "conf": "UEFA"},
    ],
    "E": [
        {"pais": "Alemania",             "iso": "GER", "conf": "UEFA"},
        {"pais": "Curazao",              "iso": "CUW", "conf": "CONCACAF"},
        {"pais": "Costa de Marfil",      "iso": "CIV", "conf": "CAF"},
        {"pais": "Ecuador",              "iso": "ECU", "conf": "CONMEBOL"},
    ],
    "F": [
        {"pais": "Paises Bajos",         "iso": "NED", "conf": "UEFA"},
        {"pais": "Japon",                "iso": "JPN", "conf": "AFC"},
        {"pais": "Tunez",                "iso": "TUN", "conf": "CAF"},
        {"pais": "Suecia",               "iso": "SWE", "conf": "UEFA"},
    ],
    "G": [
        {"pais": "Belgica",              "iso": "BEL", "conf": "UEFA"},
        {"pais": "Egipto",               "iso": "EGY", "conf": "CAF"},
        {"pais": "Iran",                 "iso": "IRN", "conf": "AFC"},
        {"pais": "Nueva Zelanda",        "iso": "NZL", "conf": "OFC"},
    ],
    "H": [
        {"pais": "Espana",               "iso": "ESP", "conf": "UEFA"},
        {"pais": "Cabo Verde",           "iso": "CPV", "conf": "CAF"},
        {"pais": "Arabia Saudita",       "iso": "KSA", "conf": "AFC"},
        {"pais": "Uruguay",              "iso": "URU", "conf": "CONMEBOL"},
    ],
    "I": [
        {"pais": "Francia",              "iso": "FRA", "conf": "UEFA"},
        {"pais": "Senegal",              "iso": "SEN", "conf": "CAF"},
        {"pais": "Noruega",              "iso": "NOR", "conf": "UEFA"},
        {"pais": "Iraq",                 "iso": "IRQ", "conf": "AFC"},
    ],
    "J": [
        {"pais": "Argentina",            "iso": "ARG", "conf": "CONMEBOL"},
        {"pais": "Argelia",              "iso": "ALG", "conf": "CAF"},
        {"pais": "Austria",              "iso": "AUT", "conf": "UEFA"},
        {"pais": "Jordania",             "iso": "JOR", "conf": "AFC"},
    ],
    "K": [
        {"pais": "Portugal",             "iso": "POR", "conf": "UEFA"},
        {"pais": "Colombia",             "iso": "COL", "conf": "CONMEBOL"},
        {"pais": "Uzbekistan",           "iso": "UZB", "conf": "AFC"},
        {"pais": "DR Congo",             "iso": "COD", "conf": "CAF"},
    ],
    "L": [
        {"pais": "Inglaterra",           "iso": "ENG", "conf": "UEFA"},
        {"pais": "Croacia",              "iso": "CRO", "conf": "UEFA"},
        {"pais": "Ghana",                "iso": "GHA", "conf": "CAF"},
        {"pais": "Panama",               "iso": "PAN", "conf": "CONCACAF"},
    ],
}

LIGAS["Copa Mundial 2026"].update({
    "Sudafrica": 1580, "Chequia": 1670, "Bosnia y Herzegovina": 1640,
    "Haiti": 1530, "Escocia": 1680, "Estados Unidos": 1700,
    "Paraguay": 1650, "Turquia": 1690, "Curazao": 1530,
    "Costa de Marfil": 1680, "Suecia": 1720, "Egipto": 1650,
    "Nueva Zelanda": 1580, "Cabo Verde": 1590, "Noruega": 1740,
    "Iraq": 1590, "Argelia": 1660, "Austria": 1700,
    "Jordania": 1580, "Colombia": 1720, "Uzbekistan": 1620,
    "DR Congo": 1610, "Panama": 1620,
})

TEAM_IDS = {
    # Premier League
    "Arsenal": 57, "Aston Villa": 58, "Chelsea": 61, "Everton": 62, "Fulham": 63,
    "Liverpool": 64, "Manchester City": 65, "Manchester United": 66, "Newcastle": 67,
    "Tottenham": 73, "Nottingham Forest": 351, "Crystal Palace": 354,
    "Brighton": 397, "Brentford": 402, "Bournemouth": 1044, "Ipswich": 349,
    # LaLiga
    "Athletic Bilbao": 77, "Atletico Madrid": 78, "Osasuna": 79, "Espanyol": 80,
    "Barcelona": 81, "Getafe": 82, "Real Madrid": 86, "Rayo Vallecano": 87,
    "Real Betis": 90, "Real Sociedad": 92, "Villarreal": 94, "Valencia": 95,
    "Alaves": 263, "Celta Vigo": 558, "Sevilla": 559,
    # Serie A
    "Milan": 98, "Fiorentina": 99, "Roma": 100, "Atalanta": 102, "Bologna": 103,
    "Cagliari": 104, "Genoa": 107, "Inter": 108, "Juventus": 109, "Lazio": 110,
    "Parma": 112, "Napoli": 113, "Udinese": 115, "Torino": 586, "Lecce": 5890,
    "Como": 7397, "Venezia": 454,
    # Bundesliga
    "Bayer Leverkusen": 3, "Borussia Dortmund": 4, "Bayern Munich": 5,
    "VfB Stuttgart": 10, "Werder Bremen": 12, "Mainz": 15, "Augsburg": 16,
    "Freiburg": 17, "Borussia Monchengladbach": 18, "Eintracht Frankfurt": 19,
    "Union Berlin": 28, "RB Leipzig": 721, "Hoffenheim": 2,
    # Ligue 1
    "Toulouse": 511, "Brest": 512, "Marseille": 516, "Auxerre": 519,
    "Lille": 521, "Nice": 522, "Lyon": 523, "PSG": 524,
    "Rennes": 529, "Angers": 532, "Le Havre": 533, "Lens": 546, "Monaco": 548,
    "Strasbourg": 576,
}

LIGAS_API = {
    "Premier League (Inglaterra)", "LaLiga (Espana)", "Serie A (Italia)",
    "Bundesliga (Alemania)", "Ligue 1 (Francia)"
}

CODIGO_LIGA = {
    "Premier League (Inglaterra)": "PL",
    "LaLiga (Espana)": "PD",
    "Serie A (Italia)": "SA",
    "Bundesliga (Alemania)": "BL1",
    "Ligue 1 (Francia)": "FL1",
}

@st.cache_data(ttl=3600)
def obtener_tabla_posiciones(codigo_liga):
    try:
        api_key = st.secrets["FOOTBALL_API_KEY"]
        url = f"https://api.football-data.org/v4/competitions/{codigo_liga}/standings"
        headers = {"X-Auth-Token": api_key}
        resp = requests.get(url, headers=headers, timeout=10, verify=False)
        if resp.status_code != 200:
            return {}
        data = resp.json()
        tabla = {}
        for entry in data.get("standings", [{}])[0].get("table", []):
            nombre = entry["team"]["name"]
            tabla[nombre] = {
                "pos": entry["position"],
                "pts": entry["points"],
                "pj": entry["playedGames"],
                "pg": entry["won"],
                "pe": entry["draw"],
                "pp": entry["lost"],
                "gf": entry["goalsFor"],
                "gc": entry["goalsAgainst"],
            }
        return tabla
    except Exception:
        return {}

@st.cache_data(ttl=3600)
def obtener_ultimos_partidos(team_id):
    try:
        api_key = st.secrets["FOOTBALL_API_KEY"]
        url = f"https://api.football-data.org/v4/teams/{team_id}/matches?status=FINISHED&limit=5"
        headers = {"X-Auth-Token": api_key}
        resp = requests.get(url, headers=headers, timeout=10, verify=False)
        if resp.status_code != 200:
            return []
        data = resp.json()
        partidos = []
        for m in data.get("matches", [])[-5:]:
            home = m["homeTeam"]["name"]
            away = m["awayTeam"]["name"]
            gh = m["score"]["fullTime"]["home"]
            ga = m["score"]["fullTime"]["away"]
            if gh is None or ga is None:
                continue
            es_local = m["homeTeam"]["id"] == team_id
            if es_local:
                resultado = "G" if gh > ga else ("E" if gh == ga else "P")
            else:
                resultado = "G" if ga > gh else ("E" if gh == ga else "P")
            partidos.append({
                "rival": away if es_local else home,
                "score": f"{gh}-{ga}",
                "resultado": resultado,
                "local": es_local,
            })
        return partidos
    except Exception:
        return []

def calcular_ajuste_forma(partidos):
    if not partidos:
        return 0.0, "Sin datos"
    puntos = {"G": 1, "E": 0, "P": -1}
    # Dar mas peso a partidos recientes
    pesos = [0.35, 0.25, 0.20, 0.12, 0.08]
    total = 0.0
    for i, p in enumerate(reversed(partidos)):
        peso = pesos[i] if i < len(pesos) else 0.05
        total += puntos.get(p["resultado"], 0) * peso
    # total va de -1 a 1, convertir a ajuste Elo (-80 a +80)
    ajuste = round(total * 80, 1)
    resultados = [p["resultado"] for p in reversed(partidos)]
    racha = "".join(resultados)
    return ajuste, racha

def nivel_elo(elo):
    if elo >= 1850: return "ELITE"
    if elo >= 1750: return "ALTO"
    if elo >= 1650: return "MEDIO"
    return "BAJO"

def fuerza(elo):
    s = (elo - 1500.0) / 500.0
    return max(0.0, min(1.0, s))

def goles_favor(elo):
    return round(0.7 + 0.9 * fuerza(elo), 2)

def goles_contra(elo):
    return round(1.4 - 0.7 * fuerza(elo), 2)

# ----- MENU LATERAL: PARAMETROS -----
st.sidebar.header("PARAMETROS")

OPCIONES_LIGA = list(LIGAS.keys()) + ["--- Otra liga (libre) ---"]
liga = st.sidebar.selectbox("LIGA", OPCIONES_LIGA)

LIGA_LIBRE = liga == "--- Otra liga (libre) ---"

if LIGA_LIBRE:
    st.sidebar.info("Escribe cualquier equipo del mundo")
    equipo_local = st.sidebar.text_input("EQUIPO LOCAL", placeholder="Ej: Deportivo Cuenca")
    equipo_visit = st.sidebar.text_input("EQUIPO VISITANTE", placeholder="Ej: River Plate")
    if not equipo_local: equipo_local = "Equipo Local"
    if not equipo_visit: equipo_visit = "Equipo Visitante"
    elo_l_base = 1650.0
    elo_v_base = 1650.0
else:
    equipos_liga = list(LIGAS[liga].keys())
    equipo_local = st.sidebar.selectbox("EQUIPO LOCAL", equipos_liga, index=0)
    equipo_visit = st.sidebar.selectbox("EQUIPO VISITANTE", equipos_liga, index=1)
    elo_l_base = float(LIGAS[liga][equipo_local])
    elo_v_base = float(LIGAS[liga][equipo_visit])

st.sidebar.markdown("---")
analizar = st.sidebar.button("ANALIZAR")
mejores_hoy = st.sidebar.button("TOP 5 PARTIDOS RECOMENDADOS")
partidos_hoy = st.sidebar.button("TOP 5 PARTIDOS DE HOY")

partido = equipo_local + " vs " + equipo_visit

if equipo_local == equipo_visit:
    st.warning("El equipo local y el visitante no pueden ser el mismo. Cambia uno de los dos.")

gf_l, gc_l = goles_favor(elo_l_base), goles_contra(elo_l_base)
gf_v, gc_v = goles_favor(elo_v_base), goles_contra(elo_v_base)
lam_base = round((gf_l + gc_v) / 2.0 * 1.05, 2)
mu_base  = round((gf_v + gc_l) / 2.0 * 0.88, 2)

st.markdown("### 1. Datos de los equipos (autollenados desde la liga, editables)")
c1, c2 = st.columns(2)
with c1:
    st.markdown("**" + equipo_local + " (LOCAL)**")
    elo_local = st.number_input("Elo Local", value=elo_l_base, step=10.0,
                                key="elo_l_" + liga + equipo_local)
    goles_local = st.number_input("Goles esperados Local", min_value=0.1, value=lam_base, step=0.1,
                                  key="gl_" + liga + equipo_local + equipo_visit)
with c2:
    st.markdown("**" + equipo_visit + " (VISITANTE)**")
    elo_visit = st.number_input("Elo Visitante", value=elo_v_base, step=10.0,
                                key="elo_v_" + liga + equipo_visit)
    goles_visit = st.number_input("Goles esperados Visitante", min_value=0.1, value=mu_base, step=0.1,
                                  key="gv_" + liga + equipo_local + equipo_visit)

c3, c4, c5 = st.columns(3)
with c3:
    ventaja = st.number_input("Ventaja de localia (Elo)", value=60.0, step=5.0)
with c4:
    rho = st.number_input("Rho Dixon-Coles", value=-0.05, step=0.01, format="%.2f")
with c5:
    tarjetas_esp = st.number_input("Tarjetas esperadas (total)", min_value=0.1, value=4.0, step=0.5)

peso_elo = st.slider("Peso del modelo Elo en el 1X2 (resto = Poisson)", 0.0, 1.0, 0.5, 0.05)

def poisson(k, lam):
    return math.exp(-lam) * (lam ** k) / math.factorial(k)

def tau(x, y, lam, mu, rho):
    if x == 0 and y == 0: return 1 - lam * mu * rho
    if x == 0 and y == 1: return 1 + lam * rho
    if x == 1 and y == 0: return 1 + mu * rho
    if x == 1 and y == 1: return 1 - rho
    return 1.0

def calcular_probabilidades(elo_l, elo_v, vent, lam, mu, rho, tarjetas, elo_l_raw=None, elo_v_raw=None):
    exp_local = 1 / (1 + 10 ** (-((elo_l + vent) - elo_v) / 400))

    nmax = 9
    matriz = [[0.0] * nmax for _ in range(nmax)]
    total = 0.0
    for x in range(nmax):
        for y in range(nmax):
            p = poisson(x, lam) * poisson(y, mu) * tau(x, y, lam, mu, rho)
            matriz[x][y] = p
            total += p
    for x in range(nmax):
        for y in range(nmax):
            matriz[x][y] /= total

    p_home_p = sum(matriz[x][y] for x in range(nmax) for y in range(nmax) if x > y)
    p_draw   = sum(matriz[i][i] for i in range(nmax))
    p_away_p = sum(matriz[x][y] for x in range(nmax) for y in range(nmax) if x < y)

    ratio_poisson = p_home_p / (p_home_p + p_away_p)
    ratio_final   = peso_elo * exp_local + (1 - peso_elo) * ratio_poisson
    p_local = (1 - p_draw) * ratio_final
    p_visit = (1 - p_draw) * (1 - ratio_final)

    p_btts_si = sum(matriz[x][y] for x in range(1, nmax) for y in range(1, nmax))
    p_over25  = sum(matriz[x][y] for x in range(nmax) for y in range(nmax) if x + y >= 3)
    p_no_gol  = matriz[0][0]
    p_first_local = (1 - p_no_gol) * lam / (lam + mu)
    p_first_visit = (1 - p_no_gol) * mu  / (lam + mu)

    def goles_equipo(es_local, umbral):
        prob = 0.0
        for x in range(nmax):
            for y in range(nmax):
                g = x if es_local else y
                if g >= umbral:
                    prob += matriz[x][y]
        return prob

    p_tarj_si = 1 - sum(poisson(k, tarjetas) for k in range(4))

    # Corners: basado en fuerza de ataque (Elo)
    elo_l = elo_l_raw if elo_l_raw is not None else elo_l
    elo_v = elo_v_raw if elo_v_raw is not None else elo_v
    corners_local  = round(3.5 + 4.0 * fuerza(elo_l), 2)
    corners_visit  = round(3.0 + 3.5 * fuerza(elo_v), 2)
    corners_total  = round(corners_local + corners_visit, 2)
    p_over85_corn  = 1 - sum(poisson(k, corners_total) for k in range(9))
    p_over105_corn = 1 - sum(poisson(k, corners_total) for k in range(11))

    celdas = [(f"{x}-{y}", matriz[x][y]) for x in range(nmax) for y in range(nmax)]
    celdas.sort(key=lambda c: c[1], reverse=True)
    top3 = celdas[:3]

    return {
        ("Resultado 1X2", "Local"):                              p_local,
        ("Resultado 1X2", "Empate"):                             p_draw,
        ("Resultado 1X2", "Visitante"):                          p_visit,
        ("Equipo que marca primero", "Local"):                   p_first_local,
        ("Equipo que marca primero", "Visitante"):               p_first_visit,
        ("Equipo que marca primero", "Sin gol"):                 p_no_gol,
        ("Ambos marcan (BTTS)", "Si"):                           p_btts_si,
        ("Ambos marcan (BTTS)", "No"):                           1 - p_btts_si,
        ("Total goles >2.5", "Si"):                              p_over25,
        ("Total goles >2.5", "No"):                              1 - p_over25,
        ("Goles totales Local", ">0.5"):                         goles_equipo(True, 1),
        ("Goles totales Local", ">1.5"):                         goles_equipo(True, 2),
        ("Goles totales Local", ">2.5"):                         goles_equipo(True, 3),
        ("Goles totales Visitante", ">0.5"):                     goles_equipo(False, 1),
        ("Goles totales Visitante", ">1.5"):                     goles_equipo(False, 2),
        ("Goles totales Visitante", ">2.5"):                     goles_equipo(False, 3),
        ("Cualquier equipo gana", "Local o Visitante (No empate)"): 1 - p_draw,
        ("Probabilidad total tarjetas", ">3.5 Si"):              p_tarj_si,
        ("Probabilidad total tarjetas", ">3.5 No"):              1 - p_tarj_si,
        ("Corners Local (promedio esperado)", f"{corners_local}"): corners_local / 10,
        ("Corners Visitante (promedio esperado)", f"{corners_visit}"): corners_visit / 10,
        ("Corners Total (promedio esperado)", f"{corners_total}"): corners_total / 15,
        ("Corners totales >8.5", "Si"):                          p_over85_corn,
        ("Corners totales >8.5", "No"):                          1 - p_over85_corn,
        ("Corners totales >10.5", "Si"):                         p_over105_corn,
        ("Corners totales >10.5", "No"):                         1 - p_over105_corn,
        ("Marcadores mas probables", f"Top 1: {top3[0][0]}"):   top3[0][1],
        ("Marcadores mas probables", f"Top 2: {top3[1][0]}"):   top3[1][1],
        ("Marcadores mas probables", f"Top 3: {top3[2][0]}"):   top3[2][1],
    }

@st.cache_data(ttl=3600)
def obtener_partidos_hoy():
    try:
        api_key = st.secrets["FOOTBALL_API_KEY"]
        from datetime import timezone, timedelta
        ecuador_tz = timezone(timedelta(hours=-5))
        hoy = datetime.now(ecuador_tz).strftime("%Y-%m-%d")
        url = f"https://api.football-data.org/v4/matches?date={hoy}"
        headers = {"X-Auth-Token": api_key}
        resp = requests.get(url, headers=headers, timeout=10, verify=False)
        if resp.status_code != 200:
            return [], f"Error API: {resp.status_code} - {resp.text[:200]}"
        data = resp.json()
        partidos = []
        for m in data.get("matches", []):
            estado = m.get("status", "")
            if estado not in ("SCHEDULED", "TIMED", "IN_PLAY", "PAUSED", "LIVE", "FINISHED"):
                continue
            local = m["homeTeam"]["name"]
            visit = m["awayTeam"]["name"]
            liga  = m.get("competition", {}).get("name", "Internacional")
            partidos.append({"local": local, "visit": visit, "liga": liga})
        return partidos, None
    except Exception as e:
        return [], str(e)

def buscar_elo(nombre):
    nombre_lower = nombre.lower()
    for nombre_liga, equipos in LIGAS.items():
        for equipo, elo in equipos.items():
            if equipo.lower() in nombre_lower or nombre_lower in equipo.lower():
                return float(elo)
    return 1650.0

def generar_top5_partidos():
    seed = int(datetime.now().strftime("%Y%m%d"))
    random.seed(seed)
    ligas_disponibles = [l for l in LIGAS.keys() if l != "Copa Mundial 2026"]
    candidatos = []
    for nombre_liga in ligas_disponibles:
        equipos = list(LIGAS[nombre_liga].keys())
        if len(equipos) < 2:
            continue
        pares = [(equipos[i], equipos[j]) for i in range(len(equipos)) for j in range(i+1, len(equipos))]
        seleccionados = random.sample(pares, min(3, len(pares)))
        for loc, vis in seleccionados:
            elo_l = float(LIGAS[nombre_liga][loc])
            elo_v = float(LIGAS[nombre_liga][vis])
            gf_l2 = goles_favor(elo_l); gc_l2 = goles_contra(elo_l)
            gf_v2 = goles_favor(elo_v); gc_v2 = goles_contra(elo_v)
            lam2 = round((gf_l2 + gc_v2) / 2.0 * 1.05, 2)
            mu2  = round((gf_v2 + gc_l2) / 2.0 * 0.88, 2)
            p = calcular_probabilidades(elo_l, elo_v, 60.0, lam2, mu2, -0.05, 4.0)
            pl = p[("Resultado 1X2", "Local")]
            pe = p[("Resultado 1X2", "Empate")]
            pv = p[("Resultado 1X2", "Visitante")]
            mejor_prob = max(pl, pe, pv)
            if mejor_prob >= 0.50:
                candidatos.append({
                    "liga": nombre_liga, "local": loc, "visit": vis,
                    "p_local": pl, "p_empate": pe, "p_visit": pv,
                    "mejor_prob": mejor_prob,
                    "favorito": "LOCAL" if pl == mejor_prob else ("EMPATE" if pe == mejor_prob else "VISITANTE"),
                })
    candidatos.sort(key=lambda x: x["mejor_prob"], reverse=True)
    return candidatos[:5]

plan_actual = st.session_state.get("usuario_plan", "gratis")
limite_actual = LIMITES.get(plan_actual, 3)
if plan_actual != "pro":
    st.sidebar.info(f"Plan {plan_actual.upper()} — {limite_actual} pronosticos/dia")

if analizar and equipo_local != equipo_visit and not verificar_limite():
    st.error("Has alcanzado tu limite diario de pronosticos.")
    st.warning(f"Tienes el plan **{plan_actual.upper()}** ({limite_actual} pronosticos/dia).")
    st.markdown(f"### Quieres mas pronosticos?")
    col1, col2 = st.columns(2)
    col1.markdown("**Plan Basic — $5/mes**\n- 5 pronosticos por dia")
    col2.markdown("**Plan Pro — $10/mes**\n- Pronosticos ilimitados")
    st.link_button("Contactar por WhatsApp para suscribirte", WHATSAPP)
    st.stop()

if analizar and equipo_local != equipo_visit:
    # Ajuste por forma reciente si hay datos de API
    liga_es_api = not LIGA_LIBRE and liga in LIGAS_API
    ajuste_l = ajuste_v = 0.0
    racha_l = racha_v = None
    ultimos_l = ultimos_v = []

    if liga_es_api:
        tid_l = next((tid for k, tid in TEAM_IDS.items() if k.lower() in equipo_local.lower() or equipo_local.lower() in k.lower()), None)
        tid_v = next((tid for k, tid in TEAM_IDS.items() if k.lower() in equipo_visit.lower() or equipo_visit.lower() in k.lower()), None)
        if tid_l:
            ultimos_l = obtener_ultimos_partidos(tid_l)
            ajuste_l, racha_l = calcular_ajuste_forma(ultimos_l)
        if tid_v:
            ultimos_v = obtener_ultimos_partidos(tid_v)
            ajuste_v, racha_v = calcular_ajuste_forma(ultimos_v)

    elo_local_ajustado = elo_local + ajuste_l
    elo_visit_ajustado = elo_visit + ajuste_v

    probs = calcular_probabilidades(
        elo_local_ajustado, elo_visit_ajustado, ventaja, goles_local, goles_visit, rho, tarjetas_esp,
        elo_l_raw=elo_local_ajustado, elo_v_raw=elo_visit_ajustado
    )

    filas = []
    for (opcion, evento), P in probs.items():
        cuota_justa = (1 / P) if P > 0 else 0.0
        filas.append({
            "Opcion": opcion,
            "Evento posible": evento,
            "Probabilidad de exito (P)": round(P, 4),
            "Probabilidad %": f"{P * 100:.2f}%",
            "Cuota justa (1/P)": round(cuota_justa, 2),
        })
    resultado = pd.DataFrame(filas)

    st.markdown("---")
    st.markdown(f"## Analisis: {partido}")
    st.write(f"**Liga:** {liga}")

    p_loc = probs[("Resultado 1X2", "Local")]
    p_emp = probs[("Resultado 1X2", "Empate")]
    p_vis = probs[("Resultado 1X2", "Visitante")]

    # --- CAPA B: VALIDACION CON IA ---
    ia_resultado = None
    if VALIDACION_IA_ACTIVA:
        with st.spinner("Validando pronostico con IA..."):
            ia_resultado = validar_con_ia(
                equipo_local, equipo_visit, liga,
                elo_local_ajustado, elo_visit_ajustado,
                p_loc, p_emp, p_vis,
                probs.get(("Total goles >2.5", "Si"), 0),
                probs.get(("Ambos marcan (BTTS)", "Si"), 0),
            )
        if ia_resultado:
            ajuste_ia = ia_resultado.get("ajuste_sugerido", 0.0)
            if abs(ajuste_ia) > 0.001:
                p_loc = max(0.01, min(0.98, p_loc + ajuste_ia))
                p_vis = max(0.01, min(0.98, p_vis - ajuste_ia * 0.5))
                p_emp = max(0.01, 1.0 - p_loc - p_vis)
            # Indicador de confianza visible
            confianza = ia_resultado.get("confianza", "media")
            color_conf = {"alta": "#2ecc71", "media": "#e67e22", "baja": "#e74c3c"}.get(confianza, "#aaa")
            icono_conf = {"alta": "ALTA", "media": "MEDIA", "baja": "BAJA"}.get(confianza, "?")
            alertas = ia_resultado.get("alertas", [])
            alertas_html = "".join(f"<li style='margin:3px 0'>{a}</li>" for a in alertas) if alertas else "<li>Sin alertas</li>"
            st.markdown(f"""
            <div style='background:#0e1a2b;border:1px solid {color_conf};border-radius:8px;padding:10px 16px;margin-bottom:8px;display:flex;align-items:center;gap:14px'>
              <span style='color:{color_conf};font-weight:900;font-size:13px;white-space:nowrap'>IA: Confianza {icono_conf}</span>
              <span style='color:#aab8d0;font-size:12px'>{ia_resultado.get("justificacion","")}</span>
            </div>""", unsafe_allow_html=True)
            with st.expander("Ver alertas y detalle de la IA", expanded=(confianza == "baja")):
                st.markdown(f"**Alertas del modelo:**\n<ul style='color:#e8edf5'>{alertas_html}</ul>", unsafe_allow_html=True)
                if abs(ajuste_ia) > 0.001:
                    st.caption(f"Ajuste aplicado: {ajuste_ia*100:+.1f}pp sobre P(Local)")
                else:
                    st.caption("Sin ajuste aplicado — probabilidades del modelo sin cambios.")

    # Mostrar ajuste de forma si aplica
    if liga_es_api and (ajuste_l != 0 or ajuste_v != 0):
        f1, f2 = st.columns(2)
        def color_ajuste(a):
            return "#2ecc71" if a > 0 else ("#e74c3c" if a < 0 else "#aaaaaa")
        signo_l = "+" if ajuste_l >= 0 else ""
        signo_v = "+" if ajuste_v >= 0 else ""
        f1.markdown(f"**Forma reciente {equipo_local}:** <span style='color:{color_ajuste(ajuste_l)};font-weight:bold'>{signo_l}{ajuste_l} Elo</span> | Racha: `{racha_l}`", unsafe_allow_html=True)
        f2.markdown(f"**Forma reciente {equipo_visit}:** <span style='color:{color_ajuste(ajuste_v)};font-weight:bold'>{signo_v}{ajuste_v} Elo</span> | Racha: `{racha_v}`", unsafe_allow_html=True)

    st.markdown("### Resumen del resultado (1X2)")
    r1, r2, r3 = st.columns(3)
    r1.metric("LOCAL gana",      f"{p_loc * 100:.1f}%", f"Cuota justa {1/p_loc:.2f}")
    r2.metric("EMPATE",          f"{p_emp * 100:.1f}%", f"Cuota justa {1/p_emp:.2f}")
    r3.metric("VISITANTE gana",  f"{p_vis * 100:.1f}%", f"Cuota justa {1/p_vis:.2f}")

    favorito = max(
        [("LOCAL", p_loc), ("EMPATE", p_emp), ("VISITANTE", p_vis)],
        key=lambda t: t[1],
    )
    st.markdown(f"<div style='background:#1a3a1a;border-left:4px solid #2ecc71;border-radius:8px;padding:12px 18px;color:#e8f5e8;font-size:15px;font-weight:600'>Resultado mas probable: {favorito[0]} ({favorito[1] * 100:.1f}%)</div>", unsafe_allow_html=True)

    registrar_pronostico()
    guardar_pronostico_detalle(
        equipo_local, equipo_visit, liga,
        p_loc, p_emp, p_vis,
        probs.get(("Total goles >2.5", "Si"), None),
        probs.get(("Ambos marcan (BTTS)", "Si"), None),
        peso_elo,
    )
    st.markdown("### Cuadro final consolidado (todas las opciones)")
    st.dataframe(resultado, hide_index=True, use_container_width=True)

    # --- RESUMEN AUTOMATICO EN TEXTO ---
    st.markdown("---")
    st.markdown("### Resumen ejecutivo del modelo")

    def generar_resumen(local, visit, p_loc, p_emp, p_vis, p_over25, p_btts, corners_tot, p_over85_c, top1):
        lineas = []

        # Resultado
        if p_loc >= p_vis and p_loc >= p_emp:
            tendencia = f"el modelo favorece a **{local}** como local con un {p_loc*100:.1f}% de probabilidad"
        elif p_vis >= p_loc and p_vis >= p_emp:
            tendencia = f"el modelo favorece a **{visit}** como visitante con un {p_vis*100:.1f}% de probabilidad"
        else:
            tendencia = f"el modelo ve un partido muy equilibrado con {p_emp*100:.1f}% de probabilidad de empate"

        lineas.append(f"Para el partido **{local}** vs **{visit}**, {tendencia}.")

        # Goles
        if p_over25 >= 0.60:
            lineas.append(f"En cuanto a goles, se espera un partido con **mas de 2.5 goles** ({p_over25*100:.1f}% de probabilidad).")
        else:
            lineas.append(f"En cuanto a goles, el modelo anticipa un partido de **pocos goles**, con {(1-p_over25)*100:.1f}% de probabilidad de quedar en 2 goles o menos.")

        # BTTS
        if p_btts >= 0.55:
            lineas.append(f"Es probable que **ambos equipos anoten** ({p_btts*100:.1f}%).")
        else:
            lineas.append(f"No es probable que ambos equipos anoten ({(1-p_btts)*100:.1f}% de que alguno se quede en cero).")

        # Corners
        if p_over85_c >= 0.60:
            lineas.append(f"En corners, se espera un partido activo con **mas de 8.5 corners** ({p_over85_c*100:.1f}% de probabilidad).")
        else:
            lineas.append(f"En corners, el modelo sugiere un volumen moderado (promedio esperado: {corners_tot:.1f} corners en total).")

        # Marcador mas probable
        lineas.append(f"El marcador mas probable segun el modelo es **{top1}**.")

        # Doble oportunidad
        p_1x = p_loc + p_emp
        p_x2 = p_vis + p_emp
        if p_1x >= 0.70 and p_1x >= p_x2:
            lineas.append(f"**Doble oportunidad recomendada: 1X ({local} gana o Empate)** con {p_1x*100:.1f}% de probabilidad combinada — buena opcion de bajo riesgo.")
        elif p_x2 >= 0.70:
            lineas.append(f"**Doble oportunidad recomendada: X2 ({visit} gana o Empate)** con {p_x2*100:.1f}% de probabilidad combinada — buena opcion de bajo riesgo.")

        # Conclusion
        max_p = max(p_loc, p_emp, p_vis)
        if max_p >= 0.55:
            lineas.append("El modelo muestra **alta confianza** en este pronostico. Verifica siempre en tu casa de apuestas antes de decidir.")
        elif max_p >= 0.45:
            lineas.append("El modelo muestra **confianza moderada**. Se recomienda apostar con cautela.")
        else:
            lineas.append("El modelo considera este partido **muy incierto**. Las probabilidades estan muy repartidas.")

        return " ".join(lineas)

    try:
        top1_score = "1-0"
        corners_tot_val = 9.0
        for (cat, sub) in probs.keys():
            if cat == "Marcadores mas probables" and "Top 1" in sub:
                top1_score = sub.replace("Top 1: ", "")
            if cat == "Corners Total (promedio esperado)":
                try:
                    corners_tot_val = float(sub)
                except Exception:
                    pass
        resumen_texto = generar_resumen(
            equipo_local, equipo_visit,
            p_loc, p_emp, p_vis,
            probs.get(("Total goles >2.5", "Si"), 0),
            probs.get(("Ambos marcan (BTTS)", "Si"), 0),
            corners_tot_val,
            probs.get(("Corners totales >8.5", "Si"), 0),
            top1_score
        )
        st.markdown(f"<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:16px 20px;color:#e8edf5;font-size:14px;line-height:1.7'>{resumen_texto}</div>", unsafe_allow_html=True)
    except Exception as e:
        st.warning(f"Resumen no disponible: {e}")

    # --- RENDIMIENTO DEL MODELO (colapsable) ---
    if REGISTRO_PRONOSTICOS_ACTIVO:
        with st.expander("Rendimiento del modelo (accuracy historico)", expanded=False):
            datos_rend = obtener_metricas_rendimiento()
            if not datos_rend:
                st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:12px 18px;color:#e8edf5;font-size:13px'>Aun no hay suficientes pronosticos con resultado real para mostrar metricas. Vuelve en unos dias.</div>", unsafe_allow_html=True)
            else:
                import math as _math
                total_r = len(datos_rend)
                correctos = sum(1 for d in datos_rend if d.get("correcto"))
                accuracy = correctos / total_r
                brier = 0.0
                logloss = 0.0
                for d in datos_rend:
                    res = d.get("resultado_real")
                    y1 = 1 if res == "LOCAL" else 0
                    y2 = 1 if res == "EMPATE" else 0
                    y3 = 1 if res == "VISITANTE" else 0
                    p1, p2, p3 = d["p_local"], d["p_empate"], d["p_visitante"]
                    brier += (p1-y1)**2 + (p2-y2)**2 + (p3-y3)**2
                    eps = 1e-9
                    logloss -= y1*_math.log(p1+eps) + y2*_math.log(p2+eps) + y3*_math.log(p3+eps)
                brier /= total_r
                logloss /= total_r
                rm1, rm2, rm3, rm4 = st.columns(4)
                rm1.metric("Partidos evaluados", total_r)
                rm2.metric("Accuracy 1X2", f"{accuracy*100:.1f}%")
                rm3.metric("Brier Score", f"{brier:.3f}")
                rm4.metric("Log-Loss", f"{logloss:.3f}")
                st.caption("Brier Score y Log-Loss: menor es mejor. Referencia aleatoria: Brier ~0.67, Log-Loss ~1.10")

    # --- RESUMEN DE EQUIPOS ---
    st.markdown("---")
    st.markdown("### Resumen de equipos")
    col_l, col_v = st.columns(2)

    # Cargar tabla de posiciones si aplica
    tabla_pos = {}
    if liga_es_api and liga in CODIGO_LIGA:
        tabla_pos = obtener_tabla_posiciones(CODIGO_LIGA[liga])

    def mostrar_resumen(col, nombre, elo, es_liga_api):
        with col:
            st.markdown(f"#### {nombre}")
            nivel = nivel_elo(elo)
            color_nivel = {"ELITE": "#F5C518", "ALTO": "#2ecc71", "MEDIO": "#e67e22", "BAJO": "#e74c3c"}[nivel]
            st.markdown(f"**Nivel:** <span style='color:{color_nivel};font-weight:bold'>{nivel}</span> | **Elo:** {int(elo)}", unsafe_allow_html=True)
            of = round(0.7 + 0.9 * fuerza(elo), 2)
            df_ = round(1.4 - 0.7 * fuerza(elo), 2)
            st.markdown(f"**Ataque:** {of} goles/partido | **Defensa concede:** {df_} goles/partido")

            # Tabla de posiciones
            if not liga_es_api:
                st.caption("Posiciones no disponibles — liga fuera de las 5 principales europeas.")
            elif tabla_pos:
                info_tabla = next((v for k, v in tabla_pos.items() if nombre.lower() in k.lower() or k.lower() in nombre.lower()), None)
                if info_tabla and info_tabla["pj"] > 0:
                    t1, t2, t3, t4 = st.columns(4)
                    t1.metric("Posicion", f"{info_tabla['pos']}deg")
                    t2.metric("Puntos", info_tabla["pts"])
                    t3.metric("PJ", info_tabla["pj"])
                    t4.metric("GF/GC", f"{info_tabla['gf']}/{info_tabla['gc']}")
                elif info_tabla:
                    st.caption("Temporada aun no iniciada — tabla sin datos.")
            team_id = None
            if es_liga_api:
                for key, tid in TEAM_IDS.items():
                    if key.lower() in nombre.lower() or nombre.lower() in key.lower():
                        team_id = tid
                        break
            if team_id:
                with st.spinner("Cargando ultimos partidos..."):
                    ultimos = obtener_ultimos_partidos(team_id)
                if ultimos:
                    st.markdown("**Ultimos 5 partidos:**")
                    for p in ultimos:
                        loc_str = "Local" if p["local"] else "Visitante"
                        color_r = "#2ecc71" if p["resultado"] == "G" else ("#e67e22" if p["resultado"] == "E" else "#e74c3c")
                        etiq = "GANO" if p["resultado"] == "G" else ("EMPATO" if p["resultado"] == "E" else "PERDIO")
                        st.markdown(f"<span style='color:{color_r};font-weight:bold'>{etiq}</span> ({loc_str}) vs {p['rival']} — **{p['score']}**", unsafe_allow_html=True)
                else:
                    st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>Historial no disponible en este momento — la liga puede estar en temporada baja.</div>", unsafe_allow_html=True)
            else:
                st.markdown("**Perfil estimado por modelo:**")
                pct_nivel = round(max(0, min(1, (elo - 1200) / 800)) * 100, 1)
                color_barra = {"ELITE": "#F5C518", "ALTO": "#2ecc71", "MEDIO": "#e67e22", "BAJO": "#e74c3c"}[nivel_elo(elo)]
                st.markdown(f"""
                <div style='background:#1e2a38;border-radius:6px;height:14px;width:100%;margin:4px 0 8px 0'>
                  <div style='background:{color_barra};width:{pct_nivel}%;height:14px;border-radius:6px'></div>
                </div>
                <small style='color:#aaa'>{pct_nivel}% del nivel maximo</small>
                """, unsafe_allow_html=True)
                st.caption("Este equipo no pertenece a las ligas con historial disponible. Se muestra perfil estimado por el modelo.")

    mostrar_resumen(col_l, equipo_local, elo_local_ajustado, liga_es_api)
    mostrar_resumen(col_v, equipo_visit, elo_visit_ajustado, liga_es_api)

    st.markdown("---")
    st.markdown("**Comparativa de nivel entre equipos:**")
    def barra_html(nombre, elo_val):
        pct = round(max(0, min(1, (elo_val - 1200) / 800)) * 100, 1)
        nivel = nivel_elo(elo_val)
        color = {"ELITE": "#F5C518", "ALTO": "#2ecc71", "MEDIO": "#e67e22", "BAJO": "#e74c3c"}[nivel]
        return f"""
        <div style='margin-bottom:10px'>
          <div style='display:flex;justify-content:space-between;margin-bottom:3px'>
            <span style='font-weight:bold'>{nombre}</span>
            <span style='color:{color};font-weight:bold'>{nivel} &nbsp;|&nbsp; Elo {int(elo_val)} &nbsp;({pct}%)</span>
          </div>
          <div style='background:#1e2a38;border-radius:6px;height:18px;width:100%'>
            <div style='background:{color};width:{pct}%;height:18px;border-radius:6px'></div>
          </div>
        </div>"""
    st.markdown(barra_html(equipo_local, elo_local) + barra_html(equipo_visit, elo_visit), unsafe_allow_html=True)

elif partidos_hoy:
    if not verificar_limite():
        st.error("Has alcanzado tu limite diario de pronosticos.")
        st.warning(f"Tienes el plan **{plan_actual.upper()}** ({limite_actual} pronosticos/dia).")
        st.link_button("Contactar por WhatsApp para suscribirte", WHATSAPP)
        st.stop()

    st.markdown("---")
    from datetime import timezone, timedelta
    ecuador_tz = timezone(timedelta(hours=-5))
    st.markdown(f"## TOP 5 PARTIDOS DE HOY — {datetime.now(ecuador_tz).strftime('%d/%m/%Y')}")

    with st.spinner("Obteniendo partidos de hoy..."):
        partidos, error_api = obtener_partidos_hoy()

    if error_api:
        st.error(f"Error al conectar con la API: {error_api}")
        st.stop()
    if not partidos:
        st.warning("No hay partidos disponibles hoy en las ligas cubiertas (Premier League, LaLiga, Serie A, Bundesliga, Ligue 1, Copa Mundial, entre otras).")
        st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>Prueba manana o usa el boton TOP 5 PARTIDOS RECOMENDADOS para ver sugerencias del modelo.</div>", unsafe_allow_html=True)
    else:
        candidatos = []
        for p in partidos:
            elo_l = buscar_elo(p["local"])
            elo_v = buscar_elo(p["visit"])
            gf_l2 = goles_favor(elo_l); gc_l2 = goles_contra(elo_l)
            gf_v2 = goles_favor(elo_v); gc_v2 = goles_contra(elo_v)
            lam2 = round((gf_l2 + gc_v2) / 2.0 * 1.05, 2)
            mu2  = round((gf_v2 + gc_l2) / 2.0 * 0.88, 2)
            pr = calcular_probabilidades(elo_l, elo_v, 60.0, lam2, mu2, -0.05, 4.0)
            pl = pr[("Resultado 1X2", "Local")]
            pe = pr[("Resultado 1X2", "Empate")]
            pv = pr[("Resultado 1X2", "Visitante")]
            mejor_prob = max(pl, pe, pv)
            candidatos.append({
                "liga": p["liga"], "local": p["local"], "visit": p["visit"],
                "p_local": pl, "p_empate": pe, "p_visit": pv,
                "mejor_prob": mejor_prob,
                "favorito": "LOCAL" if pl == mejor_prob else ("EMPATE" if pe == mejor_prob else "VISITANTE"),
            })
        candidatos.sort(key=lambda x: x["mejor_prob"], reverse=True)
        top5 = candidatos[:5]

        st.caption(f"Se encontraron {len(partidos)} partidos hoy. Mostrando los 5 con mayor probabilidad de resultado claro.")
        for i, m in enumerate(top5, 1):
            with st.container():
                st.markdown(f"### {i}. {m['local']} vs {m['visit']}")
                st.caption(f"Liga: {m['liga']}")
                c1, c2, c3, c4 = st.columns([2, 2, 2, 2])
                c1.metric("LOCAL gana",     f"{m['p_local']*100:.1f}%")
                c2.metric("EMPATE",         f"{m['p_empate']*100:.1f}%")
                c3.metric("VISITANTE gana", f"{m['p_visit']*100:.1f}%")
                color = "green" if m["mejor_prob"] >= 0.60 else "orange"
                c4.markdown(f"**Favorito:** :{color}[{m['favorito']} ({m['mejor_prob']*100:.1f}%)]")
                st.markdown(f"<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>Para analisis completo selecciona 'Otra liga (libre)' y escribe: <b>{m['local']}</b> vs <b>{m['visit']}</b></div>", unsafe_allow_html=True)
                st.markdown("---")
        registrar_pronostico()

elif mejores_hoy:
    if not verificar_limite():
        st.error("Has alcanzado tu limite diario de pronosticos.")
        st.warning(f"Tienes el plan **{plan_actual.upper()}** ({limite_actual} pronosticos/dia).")
        st.link_button("Contactar por WhatsApp para suscribirte", WHATSAPP)
        st.stop()

    st.markdown("---")
    st.markdown("## TOP 5 PARTIDOS RECOMENDADOS")
    st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>Estos partidos son seleccionados por el modelo hibrido como los de mayor probabilidad de resultado claro. Verifica en tu casa de apuestas si se juegan hoy.</div>", unsafe_allow_html=True)

    top5 = generar_top5_partidos()
    if not top5:
        st.warning("No se encontraron partidos con probabilidad suficiente. Intenta mas tarde.")
    else:
        for i, m in enumerate(top5, 1):
            with st.container():
                st.markdown(f"### {i}. {m['local']} vs {m['visit']}")
                st.caption(f"Liga: {m['liga']}")
                c1, c2, c3, c4 = st.columns([2, 2, 2, 2])
                c1.metric("LOCAL gana",    f"{m['p_local']*100:.1f}%")
                c2.metric("EMPATE",        f"{m['p_empate']*100:.1f}%")
                c3.metric("VISITANTE gana",f"{m['p_visit']*100:.1f}%")
                color = "green" if m["mejor_prob"] >= 0.60 else "orange"
                c4.markdown(f"**Favorito:** :{color}[{m['favorito']} ({m['mejor_prob']*100:.1f}%)]")
                st.markdown(f"<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>Para analisis completo: selecciona <b>{m['liga']}</b> en LIGA, pon <b>{m['local']}</b> como local y <b>{m['visit']}</b> como visitante, luego presiona ANALIZAR.</div>", unsafe_allow_html=True)
                st.markdown("---")
    registrar_pronostico()
else:
    st.markdown("<div style='background:#1a2f4a;border-left:4px solid #F5C518;border-radius:8px;padding:10px 16px;color:#e8edf5;font-size:13px'>Elige liga y equipos, revisa los datos y presiona ANALIZAR en el menu lateral.</div>", unsafe_allow_html=True)
