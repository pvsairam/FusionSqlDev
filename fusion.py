"""Run SQL on an Oracle Fusion pod through BI Publisher (username + password login).

Ported from the install script of https://github.com/pvsairam/OFSD (MIT).

How it works: one small helper (a data model + a report) is stored in the user's
BI Publisher catalog folder  /~USERNAME/FusionSQL . The data model has a single PL/SQL
data set that opens a cursor over the SQL sent in the parameter P_B64_CONTENT
(gzip + base64). The report returns CSV with "|" as the delimiter. Each query is
one SOAP 'runReport' call.
"""
import base64
import gzip
import io
import re
import time
import zipfile
from urllib.parse import quote
from xml.etree import ElementTree as ET

import requests

HELPER_FOLDER = "FusionSQL"
DM_NAME = "FusionSQL_DataModel.xdm"
RP_NAME = "FusionSQL_Report.xdo"
DATA_SOURCE = "ApplicationDB_FSCM"
PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAJYAAABzCAIAAAD16myEAAAAvUlEQVR42u3RMQ0AAAzDsPIn3ZLYM8mBEKd6XixAKIRCiFAIhVAIEQqhEAohQiEUQiFEKIRCKIQIhVAIhRChEAqhECIUQiEUQoRCKIRCiFAIhVAIEQqhEAohQiEUQiFEKIRCKIQIhVAIhRChEAqhECIUQiEUQoRCKIRCiFAIhVAIEQqhEAohQiEUQiFEKIRCKIQIhVAIhRChEAqhECIUQiEUQoRCKIRCiFAIhVAIEQqhEAohQiEUQiFEKIQ6ai55Z6I9Eu3PAAAAAElFTkSuQmCC"
NS_V2 = "http://xmlns.oracle.com/oxp/service/v2"


class FusionError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code  # 'helper-missing' | 'helper-denied' -> UI offers to install the helper


def xml_esc(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&apos;"))


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# ---------------------------------------------------------------- SOAP
class Pod:
    def __init__(self, conn, trace):
        self.url = (conn.get("podUrl") or "").rstrip("/")
        self.sso = conn.get("authType") == "SSO"
        self.trace = trace
        if conn.get("authType") not in ("BASIC", "LOCAL", "SSO", None):
            raise FusionError("This sign-in method is not supported. Use Local (username + password) or SSO.")
        if not self.url.startswith("https://"):
            raise FusionError("The Fusion pod URL must start with https://")
        if self.sso:
            # browser sign-in: the short-lived token cannot be renewed here, so ask for a new one when it runs out
            if not conn.get("token") or conn.get("tokenExpires", 0) <= time.time() + 30:
                raise FusionError("Your Fusion sign-in is missing or has expired. Sign in again.", "sso-required")
            self.token = conn["token"]
            self.user = conn.get("username") or ""
            self.password = ""
        else:
            self.user = conn.get("username") or ""
            self.password = conn.get("password") or ""
            if not self.user or not self.password:
                raise FusionError("Enter the Fusion username and password on the connection.")
        self.folder = (conn.get("folderPath") or "").rstrip("/") or f"/~{self.user}/{HELPER_FOLDER}"
        if not conn.get("folderPath") and not self.user:
            raise FusionError("Set the Fusion username (used for your My Folders path) or enter a folder path on this connection.")
        self.setup = clean_setup(conn.get("sessionSetup"))

    def call(self, step, op, inner):
        """One SOAP operation. Username login: v2 services (userID + password are the last two parameters). SSO: bearer token."""
        if self.sso:
            # The v2 services ignore a bearer token, so it goes to ExternalReportWSSService (SOAP 1.2, no user id or
            # password). A few names differ from v2 and the list of parameters has no listOfParamNameValues level.
            body = f"<v2:{op}>{inner}</v2:{op}>"
            body = body.replace("v2:listOfParamNameValues>", "v2:pnv>").replace("<v2:pnv>", "").replace("</v2:pnv>", "")
            for a, b in (("v2:createFolder>", "v2:createReportFolder>"), ("v2:uploadObject>", "v2:uploadReportObject>"),
                         ("v2:deleteObject>", "v2:deleteReport>"), ("v2:objectAbsolutePath>", "v2:reportAbsolutePath>")):
                body = body.replace(a, b)
            body = body.replace("v2:", "pub:")
            env = ('<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" '
                   'xmlns:pub="http://xmlns.oracle.com/oxp/service/PublicReportService"><soap:Header/><soap:Body>'
                   + body + "</soap:Body></soap:Envelope>")
            url = f"{self.url}/xmlpserver/services/ExternalReportWSSService"
            headers = {"Content-Type": "application/soap+xml;charset=UTF-8", "Authorization": "Bearer " + self.token}
        else:
            service = "CatalogService" if op in ("createFolder", "uploadObject", "deleteObject", "getFolderContents") else "ReportService"
            env = ('<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:v2="%s">'
                   "<soapenv:Header/><soapenv:Body><v2:%s>%s<v2:userID>%s</v2:userID><v2:password>%s</v2:password></v2:%s>"
                   "</soapenv:Body></soapenv:Envelope>") % (NS_V2, op, inner, xml_esc(self.user), xml_esc(self.password), op)
            url = f"{self.url}/xmlpserver/services/v2/{service}"
            headers = {"Content-Type": "text/xml;charset=UTF-8", "SOAPAction": '""'}
        t0 = time.time()
        try:
            r = requests.post(url, data=env.encode("utf-8"), timeout=300, headers=headers)
        except requests.RequestException as e:
            self._tr(step, False, t0, str(e))
            raise FusionError(f"Cannot reach the pod: {e}")
        ms = int((time.time() - t0) * 1000)
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            root = None
        fault = None if root is None else next((e for e in root.iter() if e.tag.endswith("}Fault") or e.tag == "Fault"), None)
        if fault is not None:
            msg = re.sub(r"\s+", " ", " ".join(fault.itertext())).strip()
            ora = re.search(r"(ORA|PLS|XDO)-[0-9]{3,6}.*$", msg)
            if ora:
                msg = re.sub(r"\s*https://docs\.oracle\.com/\S*", "", ora.group(0)).strip()
            self._tr(step, False, t0, "SOAP fault: " + msg)
            raise FusionError(msg)
        if not r.ok or root is None:
            msg = f"HTTP {r.status_code} " + re.sub(r"\s+", " ", r.text[:300])
            self._tr(step, False, t0, msg)
            raise FusionError(msg + ("  (wrong username or password, or the sign-in token was refused)" if r.status_code == 401 else ""))
        self.trace.append(f"{step}|OK|{ms}|")
        return root

    def _tr(self, step, ok, t0, msg):
        self.trace.append(f"{step}|{'OK' if ok else 'ERR'}|{int((time.time() - t0) * 1000)}|{msg}")


def field(root, name):
    for e in root.iter():
        if e.tag.split("}")[-1] == name:
            return e.text
    return None


# ---------------------------------------------------------------- helper files
def clean_setup(text):
    """Session setup: only MO_GLOBAL.* / FND_GLOBAL.* calls with plain literal arguments (keeps queries read-only)."""
    t = (text or "").strip()
    if not t:
        return None
    if not t.endswith(";"):
        t += ";"
    lit = r"('[^']*'|-?[0-9]+(\.[0-9]+)?|null)"
    call = r"(mo_global|fnd_global)\.[a-z][a-z0-9_]*\s*\(\s*(" + lit + r"(\s*,\s*" + lit + r")*)?\s*\)\s*;"
    if "]]>" in t or not re.fullmatch(r"(\s*" + call + r")+\s*", t, re.I):
        raise FusionError("Session setup accepts only calls like MO_GLOBAL.INIT('context'); or "
                          "FND_GLOBAL.<procedure>(...); with plain text or number values, each ending with a semicolon.")
    return t


def enc_sql(sql: str) -> str:
    return b64(gzip.compress(sql.encode("utf-8")))


def _meta(name, desc, prop_map, path, ess=False):
    def e(k, v):
        return f"    <entry>\n      <key><![CDATA[{k}]]></key>\n      <value><![CDATA[{v}]]></value>\n    </entry>\n"
    body = e("bip:DisplayName", name) + e("DESCRIPTION", desc)
    if ess:
        body += e("ESS_JOB_PKG_NAME", "") + e("ESS_JOB_DEF_NAME", "")
    body += e("propertyMap", prop_map) + e("path", quote(path, safe=""))
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n<metadata>\n  <entries>\n' + body + "  </entries>\n</metadata>"


def dm_xml(setup):
    cur = "  OPEN :xdo_cursor FOR"
    xml = f"""<?xml version = '1.0' encoding = 'utf-8'?>
<dataModel xmlns="http://xmlns.oracle.com/oxp/xmlp" version="2.1" xmlns:xdm="http://xmlns.oracle.com/oxp/xmlp" xmlns:xsd="http://wwww.w3.org/2001/XMLSchema" defaultDataSourceRef="{DATA_SOURCE}">
   <dataProperties>
      <property name="include_parameters" value="false"/>
      <property name="include_null_Element" value="true"/>
      <property name="include_rowsettag" value="false"/>
      <property name="exclude_tags_for_lob" value="false"/>
      <property name="EXCLUDE_LINE_FEED_AND_CARRIAGE_RETURN_FOR_LOB" value="false"/>
      <property name="xml_tag_case" value="upper"/>
      <property name="generate_output_format" value="csv"/>
      <property name="enforce_validation_status" value="true"/>
      <property name="optimize_query_executions" value="true"/>
      <property name="enable_xml_chunks" value=""/>
      <property name="sql_monitor_report_generated" value="false"/>
   </dataProperties>
   <dataSets>
      <dataSet name="GET" type="simple">
         <sql dataSourceRef="{DATA_SOURCE}" nsQuery="true" sp="true" xmlRowTagName="" bindMultiValueAsCommaSepStr="false">
            <![CDATA[DECLARE
TYPE CurType IS REF CURSOR;
xdo_cursor CurType;
BEGIN
{cur} utl_raw.cast_to_varchar2(UTL_COMPRESS.lz_uncompress(TO_BLOB(utl_encode.base64_decode(UTL_RAW.CAST_TO_RAW(:P_B64_CONTENT)))));
END;]]>
         </sql>
      </dataSet>
   </dataSets>
   <output rootName="DATA_DS" uniqueRowName="false">
      <nodeList name="GET"/>
   </output>
   <eventTriggers/>
   <lexicals/>
   <parameters>
      <parameter name="P_B64_CONTENT" defaultValue="{enc_sql('SELECT * FROM DUAL')}" dataType="xsd:string" rowPlacement="1" mandatory="true">
         <input/>
      </parameter>
   </parameters>
   <valueSets/>
   <bursting/>
   <validations>
      <validation>N</validation>
   </validations>
   <display>
      <layouts>
         <layout name="GET" left="280px" top="317px"/>
         <layout name="DATA_DS" left="0px" top="317px"/>
      </layouts>
      <groupLinks/>
   </display>
</dataModel>
"""
    if setup:  # setup calls run first, as plain statements in the data set
        xml = xml.replace(cur, setup + "\n" + cur, 1)
    return xml


def rpt_xml(dm_path):
    return f"""<?xml version = '1.0' encoding = 'utf-8'?>
<report xmlns="http://xmlns.oracle.com/oxp/xmlp" xmlns:xsd="http://wwww.w3.org/2001/XMLSchema" version="2.0" dataModel="true" useBipParameters="true" producerName="fin-financialCommon" parameterVOName="" parameterTaskFlow="" customDataControl="" cachePerUser="true" cacheSmartRefresh="false" cacheUserRefresh="false">
   <dataModel url="{xml_esc(dm_path)}"/>
   <description/>
   <property name="showControls" value="false"/>
   <property name="online" value="false"/>
   <property name="openLinkInNewWindow" value="false"/>
   <property name="autoRun" value="false"/>
   <property name="cacheDocument" value="true"/>
   <property name="showReportLinks" value="false"/>
   <property name="asynchronousRun" value="false"/>
   <property name="priority" value="normal"/>
   <property name="sendOutputAsUrl" value="insLevel"/>
   <property name="cacheDuration" value="30"/>
   <property name="controledByExtApp" value="false"/>
   <property name="ignoreEmailDomainRestrictions" value="false"/>
   <property name="saveXMLForRepublishing" value="false"/>
   <property name="disableMakeOutputPublic" value="false"/>
   <parameters paramPerLine="3" style="parameterLocation:in-horizontal;promptLocation:side;"/>
   <templates default="Default">
      <template label="Default" url="Default.xpt" type="xpt" outputFormat="csv" defaultFormat="csv" locale="en_US" active="true" viewOnline="true"/>
   </templates>
</report>
"""


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def dm_zip(setup, path):
    return b64(_zip({
        "_datamodel.xdm": dm_xml(setup),
        "sample.xml": "<?xml version = '1.0' encoding = 'utf-8'?>\n<ROWSET>\n<ROW>\n<DUMMY>X</DUMMY>\n</ROW>\n</ROWSET>\n",
        "~metadata.meta": _meta("FusionSQL Data Model", "Used by the Fusion SQL Developer app. Safe to delete; the app can install it again.", "1", path),
    }))


def rpt_zip(dm_path, path):
    layout = _zip({  # an empty layout: with output=csv BI Publisher returns the raw data set
        "businessView.xml": '<output>\n   <nodeList name="ROWSET" label="Rowset">\n      <group name="ROW" label="Row">\n         <element name="DUMMY" label="Dummy" dataType="xsd:string"/>\n      </group>\n   </nodeList>\n</output>',
        "layout.xml": '<?xml version="1.0" encoding="UTF-8"?><Report id="1"><ColorPicker/><Page id="2"><Property key="page-width" value="1056px"/><Property key="page-height" value="816px"/><Property key="margin" value="48px 48px 48px 48px"/><Property key="displayUnit" value="px"/><Property key="interactive-max-connections" value="auto"/><Body id="3"/></Page></Report>',
        "version.txt": "2.2.3",
    })
    cfg = ('<config version="1.0.0" xmlns="http://xmlns.oracle.com/oxp/config/">\n<properties>\n'
           '\t<property name="xdk-secure-io-mode">true</property>\n\t<property name="webservice-optimization">true</property>\n'
           '\t<property name="flattenxml-trim-whitespaces">true</property>\n\t<property name="csv-delimiter">|</property>\n'
           '\t<property name="csv-output-bom">false</property>\n'
           '\t<property name="ignore-case-for-catalog-object-path">true</property></properties>\n\t<fonts/>\n</config>\n')
    return b64(_zip({
        "_report.xdo": rpt_xml(dm_path),
        "Default.xpt.png": base64.b64decode(PNG_B64),
        "Default_en_US.xpt": layout,
        "xdo.cfg": cfg,
        "~metadata.meta": _meta("FusionSQL Report", "Used by the Fusion SQL Developer app. Safe to delete; the app can install it again.", "0", path, ess=True),
    }))


# ---------------------------------------------------------------- SSO sign-in page
SI_DM_NAME = "FusionSQL_SignIn_DM.xdm"
SI_RP_NAME = "FusionSQL_SignIn.xdo"


def si_dm_zip(path):
    xml = f"""<?xml version = '1.0' encoding = 'utf-8'?>
<dataModel xmlns="http://xmlns.oracle.com/oxp/xmlp" version="2.1" xmlns:xdm="http://xmlns.oracle.com/oxp/xmlp" xmlns:xsd="http://wwww.w3.org/2001/XMLSchema" defaultDataSourceRef="{DATA_SOURCE}">
   <dataProperties>
      <property name="include_parameters" value="false"/>
      <property name="include_null_Element" value="true"/>
      <property name="include_rowsettag" value="false"/>
      <property name="exclude_tags_for_lob" value="false"/>
      <property name="EXCLUDE_LINE_FEED_AND_CARRIAGE_RETURN_FOR_LOB" value="false"/>
      <property name="xml_tag_case" value="upper"/>
      <property name="generate_output_format" value="xml"/>
      <property name="enforce_validation_status" value="true"/>
      <property name="optimize_query_executions" value="true"/>
      <property name="enable_xml_chunks" value=""/>
      <property name="sql_monitor_report_generated" value="false"/>
   </dataProperties>
   <dataSets>
      <dataSet name="GET" type="simple">
         <sql dataSourceRef="{DATA_SOURCE}" nsQuery="true" sp="true" xmlRowTagName="" bindMultiValueAsCommaSepStr="false">
            <![CDATA[DECLARE
TYPE CurType IS REF CURSOR;
xdo_cursor CurType;
BEGIN
  OPEN :xdo_cursor FOR 'select ''x'' as DUMMY from dual';
END;]]>
         </sql>
      </dataSet>
   </dataSets>
   <output rootName="DATA_DS" uniqueRowName="false">
      <nodeList name="GET"/>
   </output>
   <eventTriggers/>
   <lexicals/>
   <parameters/>
   <valueSets/>
   <bursting/>
   <validations>
      <validation>N</validation>
   </validations>
   <display><layouts><layout name="GET" left="280px" top="317px"/><layout name="DATA_DS" left="0px" top="317px"/></layouts><groupLinks/></display>
</dataModel>
"""
    return b64(_zip({
        "_datamodel.xdm": xml,
        "sample.xml": "<?xml version = '1.0' encoding = 'utf-8'?>\n<ROWSET>\n<ROW>\n<DUMMY>x</DUMMY>\n</ROW>\n</ROWSET>\n",
        "~metadata.meta": _meta("FusionSQL Sign-in Data Model", "Used by the Fusion SQL Developer app for single sign-on. Safe to delete; the app can install it again.", "1", path),
    }))


SI_XSL = """<?xml version="1.0"?>
<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">
<xsl:output method="html"/>
<xsl:template match="/">
<html><head><title>Fusion SQL Developer sign-in</title></head>
<body style="font-family:sans-serif;padding:24px"><div id="m">Signing you in to Fusion SQL Developer...</div>
<script><![CDATA[
(function () {
  var TARGET = '__TARGET__';
  var msg = document.getElementById('m');
  function say(t) { msg.textContent = t; }
  function pick(o, k) { for (var n in o) { if (n.toLowerCase().replace(/_/g, '') === k) { return o[n]; } } }
  async function go() {
    try {
      var o = location.origin, x = '';
      var a = await fetch(o + '/fscmRestApi/anticsrf', { credentials: 'include', headers: { Accept: 'application/json' } });
      try { x = (await a.json()).xsrftoken || ''; } catch (e) { }
      var r = await fetch(o + '/fscmRestApi/tokenrelay', { credentials: 'include', headers: { Accept: 'application/json', 'X-XSRF-TOKEN': x } });
      var j = await r.json(), t = pick(j, 'accesstoken');
      if (!t) { throw new Error('the pod sent no token'); }
      var w = window.top.opener;
      if (!w || w.closed) { say('This window was not opened by Fusion SQL Developer. Close it, and use Check connection in the app.'); return; }
      w.postMessage({ fsd: 'sso', data: { o: o, p: pick(j, 'principal') || '', e: pick(j, 'expiresin') || 0, t: t } }, TARGET);
      say('Signed in. This window closes now.');
      setTimeout(function () { window.top.close(); }, 800);
    } catch (e) { say('Could not get the sign-in token: ' + e.message); }
  }
  go();
})();
]]></script>
</body></html>
</xsl:template>
</xsl:stylesheet>
"""


def si_rp_zip(dm_path, path, origin):
    if not valid_origin(origin):
        raise FusionError("The app address is not valid for the sign-in page.")
    rpt = f"""<?xml version = '1.0' encoding = 'utf-8'?>
<report xmlns="http://xmlns.oracle.com/oxp/xmlp" xmlns:xsd="http://wwww.w3.org/2001/XMLSchema" version="2.0" dataModel="true" useBipParameters="true" producerName="fin-financialCommon" parameterVOName="" parameterTaskFlow="" customDataControl="" cachePerUser="true" cacheSmartRefresh="false" cacheUserRefresh="false">
   <dataModel url="{xml_esc(dm_path)}"/>
   <description/>
   <property name="showControls" value="false"/>
   <property name="online" value="true"/>
   <property name="autoRun" value="true"/>
   <property name="cacheDocument" value="false"/>
   <property name="asynchronousRun" value="false"/>
   <parameters paramPerLine="3" style="parameterLocation:in-horizontal;promptLocation:side;"/>
   <templates default="Default">
      <template label="Default" url="Default.xsl" type="xsl" outputFormat="html" defaultFormat="html" locale="en_US" active="true" viewOnline="true"/>
   </templates>
</report>
"""
    return b64(_zip({
        "_report.xdo": rpt,
        "Default.xsl": SI_XSL.replace("__TARGET__", origin),
        "~metadata.meta": _meta("FusionSQL Sign-in", "Used by the Fusion SQL Developer app for single sign-on. Safe to delete; the app can install it again.", "0", path),
    }))


def valid_origin(o):
    """The app's own address, written into the sign-in page so a token can only be handed to it."""
    return bool(re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?|http://(localhost|127\.0\.0\.1)(:[0-9]{1,5})?", o or ""))


# ---------------------------------------------------------------- public API
def install_helper(conn, trace):
    """Create the folder and upload the helper data model + report, then prove they run."""
    pod = Pod(conn, trace)
    dm, rp = f"{pod.folder}/{DM_NAME}", f"{pod.folder}/{RP_NAME}"
    try:
        pod.call("ensure-folder", "createFolder", f"<v2:folderAbsolutePath>{xml_esc(pod.folder)}</v2:folderAbsolutePath>")
    except FusionError:
        pass  # exists already, or a real problem that shows up at the upload

    def up(step, path, typ, zipped):
        inner = (f"<v2:reportObjectAbsolutePathURL>{xml_esc(path)}</v2:reportObjectAbsolutePathURL>"
                 f"<v2:objectType>{typ}</v2:objectType><v2:objectZippedData>{zipped}</v2:objectZippedData>")
        for attempt in range(4):
            try:
                return pod.call(step, "uploadObject", inner)
            except FusionError as e:
                msg = str(e)
                if attempt < 3 and re.search(r"exist|already|overwrit|duplicate", msg, re.I):
                    try:  # Fusion will not overwrite: delete the old object and retry
                        pod.call("replace-old-object", "deleteObject", f"<v2:objectAbsolutePath>{xml_esc(path)}</v2:objectAbsolutePath>")
                    except FusionError:
                        pass
                    time.sleep(2 * (attempt + 1))
                elif re.search(r"security violation", msg, re.I):
                    raise FusionError(f"BI Publisher refused to create {path} (security violation). Creating a report needs a BI "
                                      "authoring role, for example BI Author or BI Administrator. Ask your Fusion admin for it.",
                                      "helper-denied")
                else:
                    raise

    up("upload-helper-datamodel", dm, "xdmz", dm_zip(pod.setup, dm))
    up("upload-helper-report", rp, "xdoz", rpt_zip(dm, rp))
    if pod.sso and valid_origin(conn.get("signinOrigin")):
        si_dm, si_rp = f"{pod.folder}/{SI_DM_NAME}", f"{pod.folder}/{SI_RP_NAME}"
        up("upload-signin-datamodel", si_dm, "xdmz", si_dm_zip(si_dm))
        up("upload-signin-page", si_rp, "xdoz", si_rp_zip(si_dm, si_rp, conn["signinOrigin"]))
        conn["signinReady"] = True
    text, _ = run(conn, "SELECT 1 AS OK FROM DUAL", 0, 1, trace)
    if "OK" not in text.upper()[:200]:
        raise FusionError("The helper was uploaded but returned unexpected output.")
    return rp


def _run_body(report, sql):
    return ("<v2:reportRequest><v2:attributeFormat>csv</v2:attributeFormat><v2:byPassCache>true</v2:byPassCache><v2:flattenXML>false</v2:flattenXML>"
            "<v2:parameterNameValues><v2:listOfParamNameValues><v2:item><v2:multiValuesAllowed>false</v2:multiValuesAllowed><v2:name>P_B64_CONTENT</v2:name>"
            "<v2:refreshParamOnChange>false</v2:refreshParamOnChange><v2:selectAll>false</v2:selectAll><v2:templateParam>false</v2:templateParam><v2:useNullForAll>false</v2:useNullForAll>"
            f"<v2:values><v2:item>{enc_sql(sql)}</v2:item></v2:values></v2:item></v2:listOfParamNameValues></v2:parameterNameValues>"
            f"<v2:reportAbsolutePath>{xml_esc(report)}</v2:reportAbsolutePath><v2:sizeOfDataChunkDownload>-1</v2:sizeOfDataChunkDownload></v2:reportRequest>")


def _helper_exists(pod, report):
    parent, name = report.rsplit("/", 1)
    try:
        root = pod.call("check-helper", "getFolderContents", f"<v2:folderAbsolutePath>{xml_esc(parent)}</v2:folderAbsolutePath>")
        return ET.tostring(root, encoding="unicode").find(">" + name + "<") > -1
    except FusionError:
        return False


def run(conn, sql, start, end, trace):
    """Returns (csv_text, unpaged) for rows start..end inclusive. Delimiter is "|"; one extra row tells the UI there is more."""
    pod = Pod(conn, trace)
    report = f"{pod.folder}/{RP_NAME}"
    sql = re.sub(r"[\s;/]+$", "", sql)
    paged = f"SELECT * FROM (\n{sql}\n) fusion_sql_page\nOFFSET {int(start)} ROWS FETCH NEXT {int(end) - int(start) + 1} ROWS ONLY"
    unpaged = False
    try:
        root = pod.call("run-sql", "runReport", _run_body(report, paged))
    except FusionError as e:
        msg = str(e)
        if "ORA-00918" in msg or "ORA-00957" in msg:  # duplicate column names break the paging wrapper
            unpaged = True
            root = pod.call("run-sql-unpaged", "runReport", _run_body(report, sql))
        elif not re.search(r"(ORA|PLS)-[0-9]{4,6}", msg) and not _helper_exists(pod, report):
            raise FusionError("The helper is not installed on this pod yet, or it needs an update.", "helper-missing")
        else:
            raise
    data = field(root, "reportBytes")
    if not data:
        raise FusionError("Publisher returned no data.")
    text = base64.b64decode(data).decode("utf-8-sig")
    return text, unpaged


