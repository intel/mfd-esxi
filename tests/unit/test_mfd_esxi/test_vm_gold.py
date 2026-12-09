# Copyright (C) 2025 Intel Corporation
# SPDX-License-Identifier: MIT

from unittest.mock import call, patch, Mock, PropertyMock

import pytest
from mfd_connect.base import ConnectionCompletedProcess
from mfd_esxi.exceptions import ESXiNotFound, ESXiRuntimeError, ESXiVMCopyTimeout
from mfd_esxi.vm_gold import ESXiVMGold, ESXiVM
from packaging.version import Version

REMOTE = "/vmfs/volumes/storage/oses"
LOCAL = "/vmfs/volumes/datastore_050"


def _result(stdout: str = "", return_code: int = 0) -> ConnectionCompletedProcess:
    return ConnectionCompletedProcess(return_code=return_code, args="command", stdout=stdout)


def _process(running: tuple = (False,), return_code: int = 0, stderr_text: str = "") -> Mock:
    """Fake `cp` process; `running` lists the values returned by successive `process.running` reads."""
    process = Mock(return_code=return_code, stderr_text=stderr_text)
    type(process).running = PropertyMock(side_effect=list(running))
    return process


class TestESXiVMGold:
    def test_initialize(self, host_gold_vmx):
        gold = ESXiVMGold(host_gold_vmx, "datastore_050", "Base_R91")
        gold.initialize()
        assert gold.datastore == "datastore_050"
        assert gold.name == "Base_R91"
        assert gold.firmware == "efi"
        assert gold.guestOS == "other-64"
        assert gold.scsi_dev == "lsisas1068"
        assert gold.primary_vmdk == "Base_R91-000001.vmdk"
        assert gold.primary_flat == "Base_R91-000001-sesparse.vmdk"
        assert gold.parent_vmdk == "Base_R91.vmdk"
        assert gold.parent_flat == "Base_R91-flat.vmdk"

    def test_exists(self, host):
        host.connection.execute_command.return_value = _result("Base_R91.vmx")
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        assert gold.exists() is True
        host.connection.execute_command.assert_called_once_with(
            command=f"ls {LOCAL}/Base_R91/*.vmx", expected_return_codes={0, 1}, shell=True
        )

    def test_exists_custom_path(self, host):
        host.connection.execute_command.return_value = _result("Base_R91.vmx")
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        assert gold.exists(path=REMOTE) is True
        host.connection.execute_command.assert_called_once_with(
            command=f"ls {REMOTE}/Base_R91/*.vmx", expected_return_codes={0, 1}, shell=True
        )

    def test_exists_missing(self, host):
        host.connection.execute_command.return_value = _result(return_code=1)
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        assert gold.exists() is False

    def test_get_version(self, host):
        host.connection.execute_command.return_value = _result("Base_R91.vmx\n20240101123456\nBase_R91.vmdk\n")
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        assert gold.get_version() == "20240101123456"
        host.connection.execute_command.assert_called_once_with(
            command=f"ls {LOCAL}/Base_R91", expected_return_codes={0, 1}, shell=True
        )

    def test_get_version_custom_path(self, host):
        host.connection.execute_command.return_value = _result("20240101123456\n")
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        assert gold.get_version(path=REMOTE) == "20240101123456"
        host.connection.execute_command.assert_called_once_with(
            command=f"ls {REMOTE}/Base_R91", expected_return_codes={0, 1}, shell=True
        )

    def test_get_version_no_marker_file(self, host):
        host.connection.execute_command.return_value = _result("Base_R91.vmx\n2024010112345\nBase_R91.vmdk\n")
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        assert gold.get_version() is None

    def test_get_version_listing_fails(self, host):
        host.connection.execute_command.return_value = _result(return_code=1)
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        assert gold.get_version() is None

    @patch("mfd_esxi.vm_gold.sleep", Mock())
    def test_copy_from_remote(self, host):
        host.connection.execute_command.side_effect = [
            _result("Base_R91.vmx"),  # remote image exists
            _result(f"1000\t{REMOTE}/Base_R91"),  # remote image size
            _result(),  # rm -rf
        ]
        process = _process(running=(False,))
        host.connection.start_process.return_value = process
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        gold.copy_from_remote(REMOTE)
        host.connection.start_process.assert_called_once_with(f"cp -a {REMOTE}/Base_R91 {LOCAL}/Base_R91")
        assert call(command=f"rm -rf {LOCAL}/Base_R91") in host.connection.execute_command.call_args_list
        process.kill.assert_not_called()

    @patch("mfd_esxi.vm_gold.sleep", Mock())
    def test_copy_from_remote_removes_destination_without_vmx(self, host):
        host.connection.execute_command.side_effect = [
            _result("Base_R91.vmx"),  # remote image exists
            _result(f"1000\t{REMOTE}/Base_R91"),  # remote image size
            _result(),  # rm -rf of an existing but incomplete destination folder
        ]
        host.connection.start_process.return_value = _process(running=(False,))
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        gold.copy_from_remote(REMOTE)
        calls = host.connection.execute_command.call_args_list
        assert call(command=f"ls {LOCAL}/Base_R91/*.vmx", expected_return_codes={0, 1}, shell=True) not in calls
        assert calls[-1] == call(command=f"rm -rf {LOCAL}/Base_R91")
        host.connection.start_process.assert_called_once_with(f"cp -a {REMOTE}/Base_R91 {LOCAL}/Base_R91")

    @patch("mfd_esxi.vm_gold.time", Mock(side_effect=[0, 1, 2]))
    @patch("mfd_esxi.vm_gold.sleep", Mock())
    def test_copy_from_remote_waits_for_exit_not_directory_size(self, host):
        host.connection.execute_command.side_effect = [
            _result("Base_R91.vmx"),  # remote image exists
            _result(f"1000\t{REMOTE}/Base_R91"),  # remote image size
            _result(),  # rm -rf
            _result(return_code=1),  # local folder not created yet
            _result(f"2000\t{LOCAL}/Base_R91"),  # local usage already above the source size
        ]
        host.connection.start_process.return_value = _process(running=(True, True, False))
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        gold.copy_from_remote(REMOTE)
        assert host.connection.execute_command.call_count == 5

    @patch("mfd_esxi.vm_gold.time", Mock(side_effect=[0, 1]))
    @patch("mfd_esxi.vm_gold.sleep", Mock())
    def test_copy_from_remote_progress_failure_does_not_abort(self, host):
        host.connection.execute_command.side_effect = [
            _result("Base_R91.vmx"),  # remote image exists
            _result(return_code=1),  # remote image size cannot be read
            _result(),  # rm -rf
            _result(return_code=2),  # progress check fails while cp is still running
        ]
        host.connection.start_process.return_value = _process(running=(True, False))
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        gold.copy_from_remote(REMOTE)
        assert host.connection.execute_command.call_args_list[-1] == call(
            command=f"du -s {LOCAL}/Base_R91", expected_return_codes=None
        )

    @patch("mfd_esxi.vm_gold.sleep", Mock())
    def test_copy_from_remote_remote_image_missing(self, host):
        host.connection.execute_command.side_effect = [_result(return_code=1)]
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        with pytest.raises(ESXiNotFound, match="Remote gold image Base_R91 does not exist"):
            gold.copy_from_remote(REMOTE)
        host.connection.start_process.assert_not_called()

    @patch("mfd_esxi.vm_gold.sleep", Mock())
    def test_copy_from_remote_copy_failed(self, host):
        host.connection.execute_command.side_effect = [
            _result("Base_R91.vmx"),  # remote image exists
            _result(f"1000\t{REMOTE}/Base_R91"),  # remote image size
            _result(),  # rm -rf
        ]
        host.connection.start_process.return_value = _process(
            running=(False,), return_code=1, stderr_text="cp: write error: No space left on device"
        )
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        with pytest.raises(ESXiRuntimeError, match="failed with exit code 1: cp: write error"):
            gold.copy_from_remote(REMOTE)

    @patch("mfd_esxi.vm_gold.time", Mock(side_effect=[0, 10]))
    @patch("mfd_esxi.vm_gold.sleep", Mock())
    def test_copy_from_remote_timeout(self, host):
        host.connection.execute_command.side_effect = [
            _result("Base_R91.vmx"),  # remote image exists
            _result(f"1000\t{REMOTE}/Base_R91"),  # remote image size
            _result(),  # rm -rf
        ]
        process = _process(running=(True,))
        host.connection.start_process.return_value = process
        gold = ESXiVMGold(host, "datastore_050", "Base_R91")
        with pytest.raises(ESXiVMCopyTimeout, match="Copying of gold image Base_R91 took too long"):
            gold.copy_from_remote(REMOTE, timeout=5)
        process.kill.assert_called_once_with()


class TestESXiVM:
    @patch("mfd_esxi.vm_gold.copy", Mock())
    @patch("mfd_esxi.vm_gold.LocalConnection", Mock())
    def test_write_vmx(self, host_gold_vmx):
        gold = ESXiVMGold(host_gold_vmx, "datastore_050", "Base_R91")
        gold.initialize()
        vm = ESXiVM(gold=gold, name="test", mng="test")
        vm.write_vmx()

    def test_attach_network_vmxnet(self, host_gold_vmx):
        gold = ESXiVMGold(host_gold_vmx, "datastore_050", "Base_R91")
        gold.initialize()
        vm = ESXiVM(gold=gold, name="test", mng="test")
        vm.attach_network("test1")
        vm.attach_network("test2", rss=True)
        assert len(vm.ethernet) == 2

    def test_attach_network_sriov(self, host_gold_vmx, mocker):
        gold = ESXiVMGold(host_gold_vmx, "datastore_050", "Base_R91")
        gold.initialize()
        vm = ESXiVM(gold=gold, name="test", mng="test")
        adapter = mocker
        adapter.pci_address = mocker
        adapter.pci_address.lspci_short = "1:2.3"
        vm.attach_network("test1", model="sriov", pf=adapter)
        assert len(vm.ethernet) == 0
        assert len(vm.pciPassthru) == 1

    def test_attach_network_ptp_old_esxi(self, host_gold_vmx_ptp_old_esxi, mocker):
        gold = ESXiVMGold(host_gold_vmx_ptp_old_esxi, "datastore_050", "Base_R91")
        gold.initialize()
        vm = ESXiVM(gold=gold, name="test", mng="test")
        host_gold_vmx_ptp_old_esxi.esxi_version = mocker
        host_gold_vmx_ptp_old_esxi.esxi_version.version = Version("8.0.2")
        adapter = mocker
        adapter.name = "vmnic4"
        vm.attach_network("test1", model="ptp", pf=adapter)
        host_gold_vmx_ptp_old_esxi.connection.execute_command.assert_called_with(
            command="lspci -p | grep :32:01.0", shell=True
        )
        assert len(vm.ethernet) == 0
        assert len(vm.pciPassthru) == 1
        if len(vm.pciPassthru) == 1:
            assert vm.pciPassthru[0]["id"] == "00000:050:01.0"

    def test_attach_network_ptp_new_esxi(self, host_gold_vmx_ptp_new_esxi, mocker):
        gold = ESXiVMGold(host_gold_vmx_ptp_new_esxi, "datastore_050", "Base_R91")
        gold.initialize()
        vm = ESXiVM(gold=gold, name="test", mng="test")
        host_gold_vmx_ptp_new_esxi.esxi_version = mocker
        host_gold_vmx_ptp_new_esxi.esxi_version.version = Version("8.0.3")
        adapter = mocker
        adapter.name = "vmnic4"
        vm.attach_network("test1", model="ptp", pf=adapter)
        host_gold_vmx_ptp_new_esxi.connection.execute_command.assert_called_with(
            command="lspci -p | grep :32:01.0", shell=True
        )
        assert len(vm.ethernet) == 0
        assert len(vm.pciPassthru) == 1
        if len(vm.pciPassthru) == 1:
            assert vm.pciPassthru[0]["id"] == "00000:050:01.0"

    def test_attach_network_ptp_new_esxi_hex(self, host_gold_vmx_ptp_new_esxi_hex, mocker):
        gold = ESXiVMGold(host_gold_vmx_ptp_new_esxi_hex, "datastore_050", "Base_R91")
        gold.initialize()
        vm = ESXiVM(gold=gold, name="test", mng="test")
        host_gold_vmx_ptp_new_esxi_hex.esxi_version = mocker
        host_gold_vmx_ptp_new_esxi_hex.esxi_version.version = Version("8.0.3")
        adapter = mocker
        adapter.name = "vmnic4"
        vm.attach_network("test1", model="ptp", pf=adapter)
        host_gold_vmx_ptp_new_esxi_hex.connection.execute_command.assert_called_with(
            command="lspci -p | grep :b1:01.0", shell=True
        )
        assert len(vm.ethernet) == 0
        assert len(vm.pciPassthru) == 1
        if len(vm.pciPassthru) == 1:
            assert vm.pciPassthru[0]["id"] == "00000:177:01.0"
