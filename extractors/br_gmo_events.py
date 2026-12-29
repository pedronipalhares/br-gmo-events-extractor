"""
Extractor for Brazilian GMO Events data from MAPA
"""
import pandas as pd
import requests as rq
import numpy as np
import datetime as dt
from datetime import datetime, timedelta
import os, re, io, ssl, urllib3, warnings
import logging
from pathlib import Path
import sys

# Add the parent directory to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from import_utils import save_dataset

from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
from urllib3.util.ssl_ import create_urllib3_context

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Offline compatibility.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from offline_io import track_run, record_series  # noqa: E402
OFFLINE_ENABLED = True

# Suppress warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.simplefilter(action='ignore', category=FutureWarning)

class TLSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        context = ssl.create_default_context()
        context.check_hostname=True
        context.verify_mode = ssl.CERT_REQUIRED
        kwargs['ssl_context'] = context
        return super(TLSAdapter, self).init_poolmanager(*args, **kwargs)

class BrazilGMOEventsExtractor:
    """Extractor for Brazilian GMO Events data from MAPA"""
    
    def __init__(self):
        """Initialize the extractor"""
        self.url = 'https://www.gov.br/agricultura/pt-br/assuntos/insumos-agropecuarios/insumos-agricolas/sementes-e-mudas/registro-nacional-de-cultivares/cultivares-ou-especies-registradas'
        self.filename = 'BR_GMO_EVENTS.csv'
        self.session = rq.Session()
        self.session.mount('https://', TLSAdapter())
        
        # Define GMO event mapping
        self.gmo_event_mapping = {
            'MON 87751, MON 87708, MON87701, MON 89788: Soja geneticamente modificada resistente a insetos e tolerante aos herbicidas dicamba e glifosato (Soja MON 87751 x MON 87708 x MON87701 x MON 89788 / Soja Combinada 1)': 'I2X',
            'MON87701 x MON89788: Soja geneticamente modificada resistente a insetos e tolerante ao herbicida glifosato (Soja Intacta RR2PRO)': 'IPRO',
            'DAS-44406-6 x DAS-81419-2: Soja geneticamente modificada resistente a insetos e tolerante aos herbicidas 2,4-D, glifosato e glufosinato de amônio (Soja Conkesta Enlist E3)': 'E3',
            'GTS-40-3-2: Soja geneticamente modificada tolerante ao herbicida glifosato (Soja Roundup Ready)': 'RR',
            'NonGmo': 'NonGmo'
        }

    def fetch_data(self):
        """Fetch data from the MAPA website"""
        try:
            logger.info("Fetching GMO events data from MAPA")
            
            # Get the page content
            response = self.session.get(self.url, verify=True)
            response.raise_for_status()
            
            # Parse the HTML to find the Excel file link
            soup = BeautifulSoup(response.text, 'html.parser')
            div = soup.find('div', id='parent-fieldname-text')
            
            excel_link = None
            for a in div.find_all('a', href=True):
                if 'insumos' in a['href']:
                    excel_link = a['href']
                    break
            
            if not excel_link:
                raise Exception("Could not find the Excel file link")
            
            # Download and read the Excel file
            excel_response = self.session.get(excel_link, verify=True)
            excel_response.raise_for_status()
            
            df = pd.read_excel(io.BytesIO(excel_response.content))
            
            # Process the data
            df = df[~df['Unnamed: 2'].isna()]
            df.columns = df.iloc[0]
            df = df[1:]
            df = df[(df['NOME COMUM'] == 'Soja')]
            
            # Rename columns based on actual structure
            column_mapping = {
                'NOME COMUM': 'Crop',
                'TIPO DE REGISTRO': 'Type',
                'REQUERENTE': 'Company',
                'NÚMERO DO PEDIDO': 'ID',
                'DATA DO REGISTRO': 'Date',
                'EVENTO DE TRANSFORMAÇÃO GENÉTICA': 'GmoEvent'
            }
            
            df = df.rename(columns=column_mapping)
            
            # Filter and process data
            df = df.filter(['Crop', 'Type', 'Company', 'ID', 'Date', 'GmoEvent'])
            df = df[df.Type == 'CULTIVAR']
            
            # Clean GmoEvent column
            df.GmoEvent = df.GmoEvent.str.replace('\t', '')
            df.GmoEvent = df.GmoEvent.fillna('NonGmo')
            
            # Map GMO events to abbreviations
            df['GmoEventAbv'] = df.GmoEvent.map(self.gmo_event_mapping)
            df.GmoEventAbv = df.GmoEventAbv.fillna('Other')
            df = df.drop(['GmoEvent'], axis=1)
            
            # Convert date
            df.Date = pd.to_datetime(df.Date)
            df['Year'] = df.Date.dt.year
            
            # Load company grouping data from the correct path
            groupcultivars_path = Path(__file__).parent.parent / 'groupings' / 'Cultivars.xlsx'
            if groupcultivars_path.exists():
                groupcultivars = pd.read_excel(groupcultivars_path)
                df = pd.merge(df, groupcultivars, on='Company', how='left')
                df.Group = df.Group.fillna('Other')
            else:
                logger.warning(f"Grouping file not found at {groupcultivars_path}")
                df['Group'] = 'Other'
            
            logger.info(f"Successfully fetched {len(df)} records")
            return df
            
        except Exception as e:
            logger.error(f"Error fetching data: {str(e)}")
            raise

    def save_to_csv(self, df):
        """Save the processed data to CSV"""
        try:
            output_path = save_dataset(df, self.filename, index=False)
            logger.info(f"Data saved to {output_path}")
        except Exception as e:
            logger.error(f"Error saving data: {str(e)}")
            raise

    def extract(self):
        """Extract and process the data"""
        df = self.fetch_data()
        self.save_to_csv(df)
        return df

def run():
    """Run the extractor"""
    with track_run("br_gmo_events") as stats:
        extractor = BrazilGMOEventsExtractor()
        df = extractor.extract()

        # Registry-style series: one row per cultivar registration. We store
        # value=1 per event and carry Crop/Type/Company/ID/GmoEventAbv/Group
        # in dims so the dashboard can aggregate (e.g. monthly counts by event
        # abbreviation or by company group).
        dims_cols = [c for c in ["Crop", "Type", "Company", "ID", "GmoEventAbv", "Group"] if c in df.columns]
        long = pd.DataFrame({
            "date": pd.to_datetime(df["Date"]).dt.date,
            "value": 1.0,
        })
        long["dims"] = df[dims_cols].apply(lambda r: {k: (None if pd.isna(v) else str(v)) for k, v in r.items()}, axis=1)
        # Drop rows with invalid dates and dedupe on (date, dims)
        long = long.dropna(subset=["date"])
        result = record_series(
            long, series_id="BR_GMO_EVENTS",
            run_id=stats["run_id"],
        )
        stats["rows_written"] += result.rows_written
        stats["rows_added"]   += result.rows_added
        stats["rows_revised"] += result.rows_revised
        logger.info(
            f"Compatibility hook: processed {result.rows_written}, added {result.rows_added}, "
            f"revised {result.rows_revised}"
        )
        return df

if __name__ == "__main__":
    run()