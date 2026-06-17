"""
Description: Save results per search criteria using SQLalchemy and SQLite
Date Created: 2024-09-01
Date Modified: 2024-09-11
Author: SPolton
Modified By: SPolton
Version: 1.6.0
Credit: The initial implementation of database.py was assisted by ChatGPT 4o Mini
"""

from os import getenv
from dotenv import load_dotenv
from logging import getLogger

from sqlalchemy import create_engine, inspect, delete, update, text
from sqlalchemy import (
    Boolean, Column, DateTime, ForeignKey, Integer,
    String, Text, UniqueConstraint
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from sqlalchemy.sql import func

load_dotenv()
DATABASE = getenv("DATABASE", "static/search_results.db")
DATABASE_URL = f"sqlite:///{DATABASE}"
engine = create_engine(DATABASE_URL, echo=False)
Session = sessionmaker(bind=engine)
session = Session()

logger = getLogger(__name__)

Base = declarative_base()

class SearchCriteria(Base):
    __tablename__ = "search_criteria"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    city = Column(String)
    category = Column(String)
    query = Column(String)
    timestamp = Column(DateTime, server_default=func.now())
    
    results = relationship("Listing", back_populates="search_criteria")

    def __repr__(self):
        return f"<SearchCriteria(id={self.id}, city={self.city}, category={self.category}, query={self.query})>"

class Listing(Base):
    __tablename__ = "results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    search_id = Column(Integer, ForeignKey("search_criteria.id"))
    order = Column(Integer)
    url = Column(Text)
    title = Column(String)
    price = Column(String)
    location = Column(String)
    image = Column(Text)
    is_new = Column(Boolean, default=True)
    timestamp = Column(DateTime, server_default=func.now())
    # Soft-delete tracking: set to now() each time URL is seen in a scrape,
    # set to NULL when the URL disappears from results.  Replaces hard delete
    # in remove_stale_results to prevent duplicate-URL re-insertion bug.
    last_seen_at = Column(DateTime, server_default=func.now())
    # Retention clock: set once (COALESCE) when a listing first goes missing;
    # cleared to NULL when it reappears (re-listed item). Cleanup purges rows
    # where expired_at is older than 30 days; media is dropped for all
    # expired rows regardless of age.
    expired_at = Column(Text, nullable=True)
    # NHTSA VIN enrichment: JSON string of decoded vehicle fields, populated by
    # the scraper when a VIN is detected in a (vehicle) listing. Optional /
    # nullable so non-car listings and missing-VIN cars are unaffected.
    vin_data = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("search_id", "url", name="uix_search_id_url"),
    )
    
    search_criteria = relationship("SearchCriteria", back_populates="results")

    def __repr__(self):
        return (f"<Listing(search_id={self.search_id}, order={self.order},\tis_new={self.is_new}, price='{self.price}',\ttitle='{self.title}')>")
    
    def to_dict(self):
        """Convert the Listing object to a dictionary."""
        json_friendly_time = self.timestamp.astimezone().strftime("%y-%m-%d %H:%M:%S%z %Z")
        return {
            "id": self.id,
            "search_id": self.search_id,
            "order": self.order,
            "url": self.url,
            "title": self.title,
            "price": self.price,
            "location": self.location,
            "image": self.image,
            "is_new": self.is_new,
            "vin_data": self.vin_data,
            "timestamp": json_friendly_time
        }


def init_db():
    """Create tables in the database if they don't exist."""
    logger.debug("init database.")
    Base.metadata.create_all(engine)
    inspector = inspect(engine)

    # Check if tables are available
    if "search_criteria" not in inspector.get_table_names():
        raise RuntimeError("Table 'search_criteria' is not available.")
    if "results" not in inspector.get_table_names():
        raise RuntimeError("Table 'results' is not available.")

    # Migration: ensure last_seen_at column exists on legacy DBs
    cols = {c["name"] for c in inspector.get_columns("results")}
    if "last_seen_at" not in cols:
        try:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE results ADD COLUMN last_seen_at DATETIME"))
                conn.execute(text("UPDATE results SET last_seen_at = COALESCE(timestamp, CURRENT_TIMESTAMP) WHERE last_seen_at IS NULL"))
                conn.commit()
            logger.info("Added last_seen_at column to results table (backfilled from timestamp)")
        except Exception as exc:
            logger.warning("Failed to add last_seen_at column: %s", exc)

    # Migration: ensure expired_at column exists on legacy DBs
    if "expired_at" not in cols:
        try:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE results ADD COLUMN expired_at TEXT"))
                conn.commit()
            logger.info("Added expired_at column to results table")
        except Exception as exc:
            logger.warning("Failed to add expired_at column: %s", exc)

    # Migration: ensure vin_data column exists (NHTSA VIN enrichment).
    # Non-destructive ADD COLUMN; safe to re-run.
    if "vin_data" not in cols:
        try:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE results ADD COLUMN vin_data TEXT"))
                conn.commit()
            logger.info("Added vin_data column to results table")
        except Exception as exc:
            logger.warning("Failed to add vin_data column: %s", exc)


def wipe_database():
    """Wipes the entire database by dropping all tables."""
    try:
        Base.metadata.drop_all(engine)
        logger.info("All tables have been dropped from the database.")
    except Exception as e:
        logger.error(f"An error occurred while wiping the database: {e}")

def get_or_insert_search_criteria(city, category, query):
    """Retrieve existing search criteria or create new if not found."""
    search_criteria = session.query(SearchCriteria).filter_by(
        city = city,
        category = category,
        query = query
    ).first()
    
    if search_criteria is None:
        search_criteria = SearchCriteria(
            city = city,
            category = category,
            query = query
        )
        session.add(search_criteria)
        session.commit()
    
    return search_criteria.id

def insert_new_results(search_id, results):
    """Insert new results into the database. Also refresh last_seen_at for
    URLs already in this search (soft-touch instead of re-insert).
    Re-seen URLs also have expired_at cleared to NULL so the retention clock
    resets if an item was previously delisted and is now relisted."""
    existing_urls = {listing.url for listing in session.query(Listing.url).filter_by(search_id=search_id).all()}
    current_urls = [r.get("url") for r in results if r.get("url")]

    # Refresh last_seen_at for URLs we've seen before in this search.
    # Also clear expired_at: if a listing reappears it is active again and
    # the retention clock resets to NULL (no expiry).
    refreshed_urls = [u for u in current_urls if u in existing_urls]
    if refreshed_urls:
        try:
            session.execute(
                update(Listing)
                .where(Listing.search_id == search_id, Listing.url.in_(refreshed_urls))
                .values(last_seen_at=func.now(), expired_at=None)
            )
            session.commit()
            logger.debug(f"Refreshed last_seen_at and cleared expired_at for {len(refreshed_urls)} existing URLs")
        except Exception as exc:
            session.rollback()
            logger.warning(f"Failed to refresh last_seen_at: {exc}")

    # Filter out results with URLs that already exist
    new_results = [
        Listing(
            search_id = search_id,
            order = index + 1,
            url = listing.get("url"),
            title = listing.get("title"),
            price = listing.get("price"),
            location = listing.get("location"),
            image = listing.get("image"),
            is_new = True,
            last_seen_at = func.now(),
            expired_at = None,
            vin_data = listing.get("vin_data"),
        )
        for index, listing in enumerate(results)
        if listing.get("url") not in existing_urls
    ]

    # Bulk insert new results
    try:
        if new_results:
            logger.info(f"Bulk inserting {len(new_results)} results.")
            # Insert one at a time to skip UNIQUE constraint violations
            # (same URL can appear across multiple CL search terms)
            inserted = 0
            for obj in new_results:
                try:
                    session.add(obj)
                    session.flush()
                    inserted += 1
                except Exception:
                    session.rollback()
            session.commit()
            if inserted < len(new_results):
                logger.info(f"Skipped {len(new_results)-inserted} duplicate URLs")
        else:
            logger.info("No new results to insert.")
    except Exception as e:
        session.rollback()  # Rollback the transaction on error
        logger.error(f"An error occurred during bulk insertion: {e}")


def set_all_not_new(search_id):
    """Update all records with the given search_id to set is_new = False."""
    try:
        logger.debug(f"set_all_not_new: Performing bulk update on search_id {search_id}")

        # Perform a bulk update of results.
        stmt = (
            update(Listing)
            .where(Listing.search_id == search_id)
            .values(is_new=False)
        )
        engine_result = session.execute(stmt)
        session.commit()
        logger.info(f"Updated {engine_result.rowcount} listings with is_new = False.")

    except Exception as e:
        session.rollback()
        logger.error(f"An error occurred while updating listing 'is_new' records: {e}")

def remove_stale_results(search_id, results):
    """Soft-mark listings no longer present in latest results.

    Sets last_seen_at=NULL for gone items. Also sets expired_at to the current
    time on the FIRST transition only (COALESCE semantics): if expired_at is
    already non-NULL from a prior scrape, it is left unchanged so the 30-day
    retention clock is not reset on each subsequent scrape.

    Does NOT delete rows -- preserves scoring history and prevents the
    duplicate-URL re-insertion bug.
    """
    try:
        latest_urls = {listing.get("url") for listing in results}

        # Use func.coalesce so expired_at is only stamped on the first miss.
        # The ORM update() supports arbitrary SQL expressions in .values().
        stmt = (
            update(Listing)
            .where(
                Listing.search_id == search_id,
                ~Listing.url.in_(latest_urls),
            )
            .values(
                last_seen_at=None,
                expired_at=func.coalesce(Listing.expired_at, func.now()),
            )
        )
        engine_result = session.execute(stmt)
        session.commit()
        logger.info(
            f"Soft-marked {engine_result.rowcount} stale listings "
            f"(last_seen_at=NULL, expired_at set on first miss only)."
        )

    except Exception as e:
        session.rollback()  # Rollback the transaction on error
        logger.error(f"An error occurred while soft-marking stale listings: {e}")

def get_results(search_id):
    """Retrieve existing results for a given search_id."""
    results = session.query(Listing).filter_by(search_id=search_id).order_by(Listing.order).all()
    logger.debug(f"get_results: returning {len(results)} results for search_id {search_id}.")
    return [listing.to_dict() for listing in results]

def get_new_results(search_id):
    """Identify and return new results labled as 'new' in the database for a given search_id."""
    new_results = session.query(Listing).filter_by(search_id=search_id, is_new=True).order_by(Listing.order).all()
    logger.debug(f"get_new_results: returning {len(new_results)} results for search_id {search_id}.")
    return [listing.to_dict() for listing in new_results]


def print_database():
    """Print the 'search_criteria' and 'results' tables to the terminal."""
    print("\nsearch_criteria table:")
    search_criteria_rows = session.query(SearchCriteria).all()
    if search_criteria_rows:
        for entry in search_criteria_rows:
            print(entry)
    else:
        print("No entries found in 'search_criteria' table.")
    
    print("\nresults table:")
    results = session.query(Listing).order_by(Listing.search_id, Listing.order).all()
    if results:
        for listing in results:
            print(listing)
    else:
        print("No entries found in 'results' table.")

if __name__ == "__main__":
    init_db()
    # wipe_database()
    # init_db()
    print_database()
