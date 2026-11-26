import datetime
import importlib.resources
import re
from pathlib import Path
from typing import Optional

import yaml
from cloudpathlib import CloudPath
from dateutil.relativedelta import relativedelta
from loguru import logger

from clms_metadata.config import Settings
from clms_metadata.constants import lookup_tables, regex
from clms_metadata.constants.attributes import Attributes
from clms_metadata.constants.content_type import FILE_FORMAT_GEOJSON
from clms_metadata.constants.lookup_tables import (
    COMPONENT_TO_PRODUCT_TYPES,
    DATASET_SHORT_NAMES,
    SPATIAL_EXTENT_MAPPING,
)
from clms_metadata.models.dataset_mapping import DatasetMapping
from clms_metadata.models.metadata import (
    ContentDate,
    IntegerAttribute,
    Metadata,
    StringAttribute,
)
from clms_metadata.models.name_list import EOAssetNameList, autocomplete
from clms_metadata.source import MetadataSource
from clms_metadata.storage import Storage


class LookupSource(MetadataSource):
    """
    Extract metadata information using lookup tables.
    """

    def __init__(
        self, settings: Settings, storage: Storage, eo_asset_name_list: EOAssetNameList
    ):
        super().__init__(settings, storage, eo_asset_name_list)
        self.mappings = load_dataset_mappings()

    def match_mappings(self, metadata: Metadata):
        """
        Match the current metadata against the dataset mappings.

        :param metadata: partial metadata instance
        :return: matched attributes if a match is found, None otherwise
        """
        for name, mapping in self.mappings.items():
            logger.debug("Trying to match dataset mapping: {}", name)
            if match := mapping.match(metadata):
                return match
        return None

    def get_info(
        self, product_files: list[Path | CloudPath], metadata: Metadata
    ) -> Metadata:
        super().get_info(product_files, metadata)

        match = self.match_mappings(metadata) or dict()

        for attr_name, attr_value in {
            k: v for k, v in match.items() if k in [a.value for a in Attributes]
        }.items():
            if isinstance(attr_value, int) or re.match(r"^\d+$", attr_value):
                attr_value = int(attr_value)
                value_type = IntegerAttribute
            else:
                value_type = StringAttribute
            metadata.add_attribute(
                name=attr_name,
                value_type=value_type,
                factory=lambda: attr_value,
            )

        if "name_suffix" in match:
            metadata.name_suffix = match["name_suffix"]

        if product_name := match.get("product_name"):
            logger.info("Found product name '{}' in lookup match", product_name)
            metadata.name = product_name

        if not metadata.dataset_identifier:
            if dataset_identifier := match.get("datasetIdentifier"):
                metadata.dataset_identifier = dataset_identifier

        metadata.add_attribute(
            name=Attributes.DATASET_SHORT_NAME,
            value_type=StringAttribute,
            factory=lambda: part
            if (part := metadata.dataset_identifier.split("_")[0])
            in DATASET_SHORT_NAMES
            else self.lookup_short_name(metadata.dataset_identifier),
        )  # TODO: check if correct
        metadata.add_attribute(
            name=Attributes.DATASET_ALIAS,
            value_type=StringAttribute,
            factory=lambda: metadata.dataset_identifier.rsplit("_", 1)[0],
        )

        if not metadata.content_date:
            logger.warning(
                "No time coverage in raster tags, using nominal date '{}' as content date",
                metadata.nominal_date,
            )
            metadata.content_date = ContentDate(
                start=metadata.nominal_date,
                end=metadata.nominal_date,
            )

        if not metadata.product_type:
            metadata.product_type = match.get(
                "productType"
            ) or self.determine_product_type(metadata.dataset_identifier)
        if not metadata.component:
            if component := match.get("component"):
                metadata.component = component
            else:
                for component, product_types in COMPONENT_TO_PRODUCT_TYPES.items():
                    if metadata.product_type in product_types:
                        metadata.component = component
                        break

        metadata.add_attribute(
            name=Attributes.AREA_OF_INTEREST,
            value_type=StringAttribute,
            factory=lambda: get_spatial_extent(metadata.dataset_identifier),
        )

        metadata.add_attribute(
            Attributes.METRIC_GRID_SPACING,
            IntegerAttribute,
            lambda: get_resolution(metadata.dataset_identifier),
        )
        metadata.add_attribute(
            name=Attributes.GRID_LABEL,
            value_type=StringAttribute,
            factory=lambda: _m.group(1)
            if (_m := regex.RESOLUTION.search(metadata.dataset_identifier))
            else None,
        )
        metadata.add_attribute(
            name=Attributes.TEMPORAL_REPEAT_RATE,
            value_type=StringAttribute,
            factory=lambda: get_temporal_grid(metadata.dataset_identifier),
        )

        if (
            metadata.get_attribute(Attributes.FILE_FORMAT).value != FILE_FORMAT_GEOJSON
            and not any(
                r.match(metadata.dataset_identifier)
                for r in (
                    regex.DATASET_NDVI_STATISTICS,
                    regex.DATASET_SWI_STATIC,
                    regex.DATASET_SWI_TIMESERIES,
                )
            )
            and not (
                regex.DATASET_CLMS_PREFIX.match(metadata.dataset_identifier)
                and any(
                    r.search(metadata.name)
                    for r in (regex.DATE_CLMS_C, regex.DATE_CLMS_P, regex.DATE_CLMS_S)
                )
            )
        ):
            temporal_grid_delta = get_relativedelta(
                metadata.get_attribute(Attributes.TEMPORAL_REPEAT_RATE).value
            )
            validate_content_date(
                metadata.content_date, metadata.nominal_date, temporal_grid_delta
            )
            if not matches_temporal_grid(metadata.content_date, temporal_grid_delta):
                logger.info(
                    "Calculating content date from nominal date and temporal grid"
                )
                metadata.content_date = calculate_content_date(
                    metadata.nominal_date,
                    temporal_grid_delta,
                )
                logger.info(
                    "Updated content date: {}", metadata.content_date.model_dump()
                )
        elif m := regex.DATASET_CLMS_PREFIX.match(metadata.dataset_identifier):
            if m_date := regex.DATE_CLMS_S.search(metadata.name):
                # a single year
                metadata.content_date = ContentDate(
                    start=datetime.datetime.strptime(m_date.group(1), "%Y"),
                    end=datetime.datetime.strptime(m_date.group(1), "%Y").replace(
                        month=12,
                        day=31,
                        hour=23,
                        minute=59,
                        second=59,
                        microsecond=999999,
                    ),
                )
            elif m_date := regex.DATE_CLMS_P.search(
                metadata.name
            ) or regex.DATE_CLMS_C.search(metadata.name):
                # extract start and end year from product name
                metadata.content_date = ContentDate(
                    start=datetime.datetime.strptime(m_date.group(1), "%Y"),
                    end=datetime.datetime.strptime(m_date.group(2), "%Y").replace(
                        month=12,
                        day=31,
                        hour=23,
                        minute=59,
                        second=59,
                        microsecond=999999,
                    ),
                )

        if (
            metadata.content_date.end.second == 59
            and metadata.content_date.end.minute % 10 == 9
            and (
                not metadata.content_date.end.microsecond
                or re.match(r"9+0*", str(metadata.content_date.end.microsecond))
            )
        ):
            # fix end date precision to microseconds
            metadata.content_date.end = metadata.content_date.end.replace(
                microsecond=999999
            )

        autocomplete(metadata.missions, metadata.instruments, self.eo_asset_name_list)

        if m := regex.SWI_STATIC.match(metadata.name):
            metadata.add_attribute(
                name=Attributes.SWI_SUB_PARAMETER,
                value_type=StringAttribute,
                factory=lambda: m.group(Attributes.SWI_SUB_PARAMETER),
            )

        if m := (
            regex.SWI_TIMESERIES.match(metadata.name)
            or regex.TOC.match(metadata.name)
            or regex.LCFM.match(metadata.name)
        ):
            metadata.add_attribute(
                name=Attributes.CELL_ID,
                value_type=StringAttribute,
                factory=lambda: m.group(Attributes.CELL_ID),
            )

        if m := regex.LSP.match(metadata.name):
            metadata.add_attribute(
                name=Attributes.VPP_SEASON,
                value_type=StringAttribute,
                factory=lambda: m.group(Attributes.VPP_SEASON),
            )
            metadata.add_attribute(
                name=Attributes.VPP_SUB_PARAMETER,
                value_type=StringAttribute,
                factory=lambda: m.group(Attributes.VPP_SUB_PARAMETER),
            )

        return metadata

    @staticmethod
    def determine_product_type(collection_id: str) -> Optional[str]:
        """
        Look for a match on the product identifier to map to the corresponding product type
        :param collection_id: The identifier of the collection
        :return: The product type of the collection if a match is found, None otherwise
        """
        try:
            [product_type] = [
                _pt
                for _regex, _pt in lookup_tables.DATASET_TO_PRODUCT_TYPE.items()
                if _regex.match(collection_id)
            ]
            return product_type
        except ValueError as e:
            logger.error(
                "Cannot determine product type from collection identifier {}",
                collection_id,
            )
            logger.error("Exception: {}", repr(e))

    @staticmethod
    def lookup_short_name(dataset_identifier: str) -> Optional[str]:
        """
        Look for the dataset short name based on the dataset identifier.
        :param dataset_identifier: dataset identifier
        :return: dataset short name iff a match is found, None otherwise
        """
        try:
            [dataset_short_name] = [
                _dsn
                for _regex, _dsn in lookup_tables.DATASET_NAME_TO_SHORT_NAME.items()
                if _regex.match(dataset_identifier)
            ]
            return dataset_short_name
        except ValueError as e:
            logger.error(
                "Cannot get short datasetShortName for dataset {}", dataset_identifier
            )
            logger.error("Exception: {}", repr(e))


def load_dataset_mappings() -> dict[str, DatasetMapping]:
    """
    Load the dataset mapping from a YAML file.

    """
    mappings = {}
    for f in importlib.resources.files("clms_metadata.resources.mappings").iterdir():
        logger.debug("Loading dataset mapping from {}", f)
        with f.open() as file:
            data = yaml.safe_load(file)
            mappings[f.name] = DatasetMapping.model_validate(data)

    return mappings


def get_resolution(collection_identifier: str) -> int | None:
    """
    Derive the resolution from the collection identifier.

    :param collection_identifier: collection identifier
    :return: nominal resolution
    """
    if match := regex.RESOLUTION.search(collection_identifier):
        factor = 1000 if match.group(3) == "km" else 1
        res_base = float(match.group(2))
        resolution = int(res_base * factor)
        return resolution
    else:
        return None


def get_spatial_extent(collection_identifier: str) -> str:
    """
    Derive the spatial extent from the collection identifier.

    :param collection_identifier: collection identifier
    :return: spatial extent as a string
    """
    if m := regex.DATASET_CLMS_PREFIX.match(collection_identifier):
        spatial_extent = m.group("spatial_extent")
    else:
        spatial_extent = collection_identifier.split("_")[1]
    if mapped_value := SPATIAL_EXTENT_MAPPING.get(spatial_extent):
        spatial_extent = mapped_value
    return spatial_extent


def get_temporal_grid(collection_identifier: str) -> str:
    """
    Derive the temporal grid from the dataset name.

    :param collection_identifier: dataset name
    :return:
    """
    if m := regex.DATASET_CLMS_PREFIX.match(collection_identifier):
        return m.group("temporal_grid")
    else:
        return collection_identifier.split("_")[3]


def get_relativedelta(temporal_grid: str) -> relativedelta:
    """
    Get a relativedelta object from the temporal grid.

    :param temporal_grid: temporal grid
    :return: relativedelta object
    """
    if temporal_grid == "daily":
        return relativedelta(days=1)
    if m := re.match(r"(\d+)daily", temporal_grid):
        return relativedelta(days=int(m.group(1)))
    if temporal_grid == "monthly":
        return relativedelta(months=1)
    if m := re.match(r"(\d+)monthly", temporal_grid):
        return relativedelta(months=int(m.group(1)))
    if temporal_grid == "yearly":
        return relativedelta(years=1)
    if m := re.match(r"(\d+)yearly", temporal_grid):
        return relativedelta(years=int(m.group(1)))
    if temporal_grid == "hourly":
        return relativedelta(hours=1)
    if m := re.match(r"(\d+)hourly", temporal_grid):
        return relativedelta(hours=int(m.group(1)))

    raise ValueError(f"Unknown temporal grid: {temporal_grid}")


def validate_content_date(
    content_date: ContentDate,
    nominal_date: datetime.datetime,
    temporal_grid: relativedelta,
):
    """
    Check that the content date is consistent with itself and with the nominal date.
    A violation is an error in the source product, so it is raised instead of corrected.

    :param content_date: ContentDate object
    :param nominal_date: nominal date of the product
    :param temporal_grid: temporal grid as a relativedelta
    :raises ValueError: if the end is before the start, or the content date does not overlap
        the nominal date +/- one temporal grid step
    """
    if content_date.end < content_date.start:
        raise ValueError(
            f"Content date end ({content_date.end}) is before start ({content_date.start})"
        )
    if (
        content_date.end < nominal_date - temporal_grid
        or content_date.start > nominal_date + temporal_grid
    ):
        raise ValueError(
            f"Content date ({content_date.start} - {content_date.end}) does not overlap "
            f"nominal date ({nominal_date}) +/- {temporal_grid}"
        )


def matches_temporal_grid(
    content_date: ContentDate, temporal_grid: relativedelta
) -> bool:
    """
    Check if the interval between the content date start and end corresponds with the temporal grid.

    First, an exact match of the interval delta and the temporal grid is checked.
    Then, the following edge cases are also considered:
      - the content date interval is 1 day longer than the temporal grid (e.g. month with 31 days)
      - the content date interval is shorter than the temporal grid (e.g. the end of the month February)

    The tolerances are proportional to the temporal grid, capped at 2 days (shorter) and 1 day (longer).

    :param content_date: ContentDate object
    :param temporal_grid: temporal grid as a relativedelta
    :return:
    """
    logger.debug("Temporal grid delta: {}", temporal_grid)
    sub_daily = not (temporal_grid.years or temporal_grid.months or temporal_grid.days)
    if not sub_daily and content_date.end.time() > datetime.time(hour=23):
        # compare with the next day at 00:00 if the end date time is close to the end of the day
        cmp_date = content_date.end.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + datetime.timedelta(days=1)
    else:
        cmp_date = content_date.end
    delta = relativedelta(
        cmp_date,
        content_date.start,
    )
    grid_length = content_date.start + temporal_grid - content_date.start
    lower_bound = (
        content_date.start
        + temporal_grid
        - min(datetime.timedelta(days=2), grid_length)
    )
    upper_bound = (
        content_date.start
        + temporal_grid
        + min(datetime.timedelta(days=1), grid_length / 2)
    )
    logger.debug("Content date delta: {}", delta)
    if delta == temporal_grid:
        return True
    elif not sub_daily and temporal_grid + relativedelta(days=1) == delta:
        return True
    elif lower_bound <= cmp_date <= upper_bound:
        return True
    else:
        return False


def calculate_content_date(
    nominal_date: datetime.datetime, temporal_grid: relativedelta
) -> ContentDate:
    """
    Calculate the content date from the nominal date and the temporal grid.
    The content date is assumed to be anchored to a temporal grid starting on the first of the month.
    There are special exceptions for the end of the grid for February and months with 31 days.

    :param nominal_date: nominal date
    :param temporal_grid: temporal grid as relativedelta
    :return: ContentDate object with derived start and end date
    """
    if not (temporal_grid.years or temporal_grid.months) and temporal_grid.days <= 1:
        # daily and sub-daily grids: one grid step from the nominal date (start of the nominal day for daily)
        start = (
            nominal_date.replace(hour=0, minute=0, second=0, microsecond=0)
            if temporal_grid.days
            else nominal_date
        )
        return ContentDate(
            start=start,
            end=start + temporal_grid - datetime.timedelta(microseconds=1),
        )

    if (nominal_date.day == 1) or (
        temporal_grid.days
        and nominal_date.day % temporal_grid.days == 1
        and not nominal_date.day == 31
    ):
        # assume nominal date as start of content date
        start = nominal_date
        next_anchor = nominal_date + temporal_grid
        if temporal_grid.days:
            if nominal_date.month != next_anchor.month or next_anchor.day == 31:
                # set next anchor to first of the next month
                next_anchor = nominal_date.replace(day=1) + relativedelta(months=1)
        end = next_anchor - datetime.timedelta(microseconds=1)
    else:
        # assume nominal date as end of content date
        prev_anchor = nominal_date + datetime.timedelta(days=1) - temporal_grid
        if temporal_grid.days and prev_anchor.day % temporal_grid.days != 1:
            anchor_count = nominal_date.day // temporal_grid.days
            if nominal_date.day == 31:
                anchor_count -= 1

            prev_anchor = nominal_date.replace(
                day=anchor_count * temporal_grid.days + 1
            )

        start = prev_anchor
        end = nominal_date.replace(hour=23, minute=59, second=59, microsecond=999999)

    return ContentDate(start=start, end=end)


def get_platform_acronym(platform_short_name: str) -> str:
    """
    Extract the platform acronym from the platform short name.
    Currently, only the behaviour for Sentinel platforms is defined.
    In all other cases, the original platform short name is returned.

    :param platform_short_name: platform short name
    :return: platform acronym
    """
    if m := regex.SENTINEL_NUM_SERIAL.match(platform_short_name):
        return f"S{m.group(2)}{m.group(3)}"
    else:
        return platform_short_name
